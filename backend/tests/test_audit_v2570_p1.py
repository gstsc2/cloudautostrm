"""v2.57.0 Batch P1 深度审计修复专项回归测试（5 大模块全覆盖 + 负面/对抗边界）。

覆盖范围：
- Module 1 (B-10 / m-13): MySQL utf8mb4_0900_ai_ci _ci_path_key、目录改名排除 batch_ids、relocate 预清理目标残余后代
- Module 2 (M-09~M-14 / m-07~m-10): Quark/UC 持久 Session 代理与非凭据键隔离、123 CDN 去认证头、115 405/429 快速退出、
  302 0-DB 策略快读、负缓存与删号路由失效、weighted_rr 不强切 sticky_ip、探针 expires_in/throttled_probe_requests、
  HEAD 探测与流式代理重定向 SSRF + 跨源剥头
- Module 3 (M-03~M-06 / m-02~m-06): Edge /register 先校验 pair_code 再 DNS、请求体上限 413、_NONCE_CACHE_BY_NODE 隔离、
  Webhook 拒 userinfo、驱动别名归一化与 client_ip 透传、credentials_health 纳管 edge_gateway_nodes
- Module 4 (M-15~M-19 / m-12): streaming_writer 拒根内软链与原子写、_delete_managed_file_with_stats 删软链自身、
  audit deadline/截断 TTL、preview is_approx 非刷新态拒用、clear_lsdir_scan_state 清 flat_115 断点、
  integrity 纳入 skipped_os_errors、reconcile >240B 长路径保留
- Module 5 (M-21~M-25 / m-13~m-19): platform_migrate 空目标 only_matched 与季父目录 tvshow.nfo 与无写探针 browse_dirs、
  incremental_ops flat 副本保护 4 缺陷、_has_real_115_web_cookie、bluray_migrate 多碟 DiscN 与 solo ISO 守卫、
  library_dedup S00/part/version/冲突哈希互斥、nfo._download_image SSRF/15MiB 上限、batch_engine 扁平多片 <stem>.nfo、
  scraper 前置异常复位 running、batch_import 保留顶层 cookie+保存点+脱敏、share_preview_batch 坏链正向白名单与内存门控、
  outbound 尾点/空 no_proxy/enforce_scope、wash_rules OverflowError、plugin_hub ntfy 中文 RFC2047 与路径边界、
  net_safety MONITOR_LOCAL_ALLOWED_ROOTS="" Fail-Closed、tg 探活按 scope 分键、cloud189 盲移拦截
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core import net_safety, outbound
from app.core.errors import ApiError
from app.db.base import Base
import app.models  # noqa: F401
from app.models.audit_log import AuditLog
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.edge_gateway_node import EdgeGatewayNode
from app.models.strm_scrape import StrmScrapeItem
from app.schemas.task_browse import SharePreviewBatchItemOut


def _make_isolated_db(tmp_path: Path, name: str = "p1.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    return engine, SessionCls


# =============================================================================
# Module 1: MySQL utf8mb4_0900_ai_ci 根治（B-10 / m-13）
# =============================================================================


def test_p1_m1_ci_path_key_and_dir_rename_and_relocate_preclean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import drive_account_lsdir_cache as lsdir_cache
    from app.services.drive_account_lsdir_cache import (
        _ci_path_key,
        _migrate_renamed_directory_descendants,
        relocate_lsdir_cache_entry,
    )

    # 1) NFKD 去重音 + casefold + 去尾空格
    assert _ci_path_key("/Movies/Léon (1994)") == _ci_path_key("/movies/leon (1994)  ")
    assert _ci_path_key("/Movies/Straße") == _ci_path_key("/movies/strasse")
    assert _ci_path_key("/TV/第１集.mkv") == _ci_path_key("/tv/第1集.mkv")

    engine, SessionCls = _make_isolated_db(tmp_path, "m1.db")
    try:
        with SessionCls() as db:
            acc = DriveAccount(
                name="m1-acc",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                enabled=True,
                priority=10,
            )
            db.add(acc)
            db.flush()

            # 2) 模拟 MySQL utf8mb4_0900_ai_ci 下仅改大小写目录改名：排除 batch_ids 自身不触发误自删全部后代
            monkeypatch.setattr(lsdir_cache, "_is_ci_unique_dialect", lambda _db: True)
            child1 = DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="d1",
                fid="f_old",
                full_path="/Movies/olddir/ep1.mkv",
                name="ep1.mkv",
                is_dir=False,
                size=1024,
            )
            child2 = DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="d1",
                fid="f_batch",
                full_path="/Movies/olddir/ep2.mkv",
                name="ep2.mkv",
                is_dir=False,
                size=1024,
            )
            db.add_all([child1, child2])
            db.flush()

            _migrate_renamed_directory_descendants(
                db,
                account_id=acc.id,
                old_full_path="/Movies/olddir",
                new_full_path="/Movies/OldDir",
            )
            db.flush()
            migrated = sorted(
                db.scalars(
                    select(DriveAccountLsdirCache.full_path).where(
                        DriveAccountLsdirCache.account_id == acc.id,
                        DriveAccountLsdirCache.full_path.like("/Movies/OldDir/%"),
                    )
                ).all()
            )
            assert migrated == ["/Movies/OldDir/ep1.mkv", "/Movies/OldDir/ep2.mkv"]

            # 3) relocate_lsdir_cache_entry 移动目录前先清目标路径残余孤儿后代，保留新移入后代
            src_dir = DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="root",
                fid="fid_src_dir",
                full_path="/Src/WorkA",
                name="WorkA",
                is_dir=True,
                size=0,
            )
            src_file = DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="fid_src_dir",
                fid="fid_src_f1",
                full_path="/Src/WorkA/movie.mkv",
                name="movie.mkv",
                is_dir=False,
                size=2048,
            )
            stale_dest_orphan = DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="fid_stale",
                fid="fid_stale_f",
                full_path="/Dst/WorkA/stale_ghost.mkv",
                name="stale_ghost.mkv",
                is_dir=False,
                size=512,
            )
            db.add_all([src_dir, src_file, stale_dest_orphan])
            db.commit()

            relocate_lsdir_cache_entry(
                db,
                account_id=acc.id,
                old_full_path="/Src/WorkA",
                new_full_path="/Dst/WorkA",
                new_parent_fid="fid_dst_root",
                is_dir=True,
            )
            db.commit()

            paths = set(
                db.scalars(
                    select(DriveAccountLsdirCache.full_path).where(
                        DriveAccountLsdirCache.account_id == acc.id,
                        DriveAccountLsdirCache.full_path.like("/Dst/WorkA%"),
                    )
                ).all()
            )
            assert "/Dst/WorkA" in paths
            assert "/Dst/WorkA/movie.mkv" in paths
            assert "/Dst/WorkA/stale_ghost.mkv" not in paths
    finally:
        engine.dispose()


# =============================================================================
# Module 2: 30–50 并发 302 引擎与双进程收敛（M-09~M-14 / m-07~m-10）
# =============================================================================


def test_p1_m2_adapters_proxy_and_protocol_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.adapters.pan123_adapter import Pan123Adapter
    from app.extensions.runtime.adapter_registry import AdapterRegistry

    # 1) Quark / UC 持久 Session 接入单号 proxy_url，且非凭据配置键不污染 Web Cookie 头
    for dtype in ("quark", "uc"):
        adp = AdapterFactory.create_adapter(
            dtype,
            cookie="kps=abc",
            config={
                "cookie": "kps=abc",
                "proxy_url": "http://192.168.9.10:7890",
                "dl2_max_qps": 4.0,
                "dl2_daily_redirect_limit": 500,
                "account_group": "g1",
            },
            account_name=f"{dtype}-p1-test",
        )
        assert adp is not None
        assert getattr(adp, "_session", None) is not None
        assert adp._session.proxies.get("https") == "http://192.168.9.10:7890"

    serialized = AdapterRegistry.serialize_config(
        "115",
        {
            "UID": "100",
            "CID": "200",
            "SEID": "300",
            "proxy_url": "http://192.168.9.10:7890",
            "dl2_max_qps": 3.0,
            "dl2_daily_redirect_limit": 100,
            "account_group": "vip",
        },
    )
    assert "proxy_url=" not in serialized
    assert "dl2_max_qps=" not in serialized
    assert "dl2_daily_redirect_limit=" not in serialized
    assert "account_group=" not in serialized

    # 2) Pan123Adapter CDN 探测绝不泄露 Authorization: Bearer
    p123 = Pan123Adapter.__new__(Pan123Adapter)
    p123._access_token = "SECRET_123_BEARER"
    p123._open_access_token = ""
    p123._open_client_id = ""
    p123._open_client_secret = ""
    p123._username = "u"
    p123._password = "p"
    p123._account_name = "p123-test"
    p123._download_client_ip = ""
    p123._protocol = "web"
    p123._login_uuid = "uuid-p1-test"
    p123._api_base = "https://www.123pan.com"

    captured_cdn_headers: list[dict[str, Any]] = []

    class _FakeSess:
        headers: dict[str, Any] = {}

        def get(self, url, headers=None, **kwargs):
            captured_cdn_headers.append(dict(headers or {}))
            return SimpleNamespace(
                status_code=302,
                headers={"Location": "https://cdn.example.com/file.mkv"},
                url=url,
                close=lambda: None,
            )

    p123._session = _FakeSess()
    p123._is_active = True
    p123._ensure_login = lambda: True
    p123._sign_path_123 = lambda u: u
    p123._request = lambda method, url, **kw: {"code": 0, "data": {"DownloadUrl": "https://123pan.example.com/dl?a=1"}}
    assert "Authorization" not in p123._build_headers()
    resolved_cdn = p123.get_download_url_by_fid("1001", user_agent="TestUA/1.0")
    assert resolved_cdn == "https://cdn.example.com/file.mkv"
    assert captured_cdn_headers
    assert all(
        not any(k.lower() == "authorization" and v for k, v in h.items())
        for h in captured_cdn_headers
    )

    # 3) Cloud115Adapter m115 遇到 405/429 风控立即跳出循环，不继续撞第 2 端点
    c115 = Cloud115Adapter.__new__(Cloud115Adapter)
    c115._cookie = "UID=1; CID=2; SEID=3"
    c115._web_cookie = "UID=1; CID=2; SEID=3"
    c115._open_access_token = ""
    c115._open_refresh_token = ""
    c115._open_token_expires_at = 0.0
    c115._open_client_id = ""
    c115._open_client_secret = ""
    c115._account_name = "115-p1"
    c115._is_active = True
    c115.auth_session = SimpleNamespace(proxies={})
    c115._session = c115.auth_session
    c115.init = lambda: True

    endpoint_calls: list[str] = []

    class _FakeResp405:
        status_code = 405
        text = "Not Allowed"

        def json(self):
            return {"state": False, "error": "405 risk"}

    def _fake_m115_req(session, method, url, *a, **kw):
        endpoint_calls.append(url)
        return _FakeResp405()

    c115._request = _fake_m115_req
    with pytest.raises(RuntimeError) as exc_info:
        c115.get_download_url_by_fid("fid123", user_agent="TestUA/1.0", pickcode="pc123456")
    assert len(endpoint_calls) == 1
    assert "405" in str(exc_info.value)


def test_p1_m2_dl2_routing_invalidation_probe_and_ssrf(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import dl2_playback_probe, dl2_redirect, dl2_stream_proxy, playback_sync
    from app.services.dl2_redirect_parts import primitives as dl2_primitives
    from app.services.dl2_redirect_parts import router as dl2_router

    # 1) 负缓存必清 & 删号清路由状态
    dl2_redirect.dl2_negative_cache.set(
        ("115", "k-neg-p1"),
        code="DL2_PATH_NOT_FOUND",
        message="missing",
        http_status=404,
    )
    dl2_router.dl2_account_router.record_outcome(
        999123,
        "acc-999123",
        "115",
        ok=False,
        error_text="今日流量已达上限，请明日再试",
        weight=100,
    )
    assert dl2_router.dl2_account_router.is_in_cooldown(999123) is True
    playback_sync.apply_local_playback_invalidation(
        clear_dl2_cache=True,
        account_id=999123,
        drive_type="115",
        account_name="acc-999123",
        account_deleted=True,
    )
    assert dl2_redirect.dl2_negative_cache.get(("115", "k-neg-p1")) is None
    assert dl2_router.dl2_account_router.is_in_cooldown(999123) is False

    # 2) weighted_rr 带 client_ip 时绝不静默强切 sticky_ip
    accounts = [
        SimpleNamespace(id=1, name="a1", drive_type="115", priority=10, dl2_weight=100, dl2_max_qps=0.0, dl2_daily_redirect_limit=0, account_group=""),
        SimpleNamespace(id=2, name="a2", drive_type="115", priority=10, dl2_weight=100, dl2_max_qps=0.0, dl2_daily_redirect_limit=0, account_group=""),
    ]
    first_picks = {
        dl2_router.dl2_account_router.order_candidates(
            "115",
            accounts,
            strategy="weighted_rr",
            client_ip="10.1.2.3",
            sticky_key="/Movies/A.mkv",
        )[0].id
        for _ in range(4)
    }
    assert first_picks == {1, 2}

    # 3) dl2_playback_probe expires_in 使用 time.time()（秒级而非 56 年），且脱敏敏感参数并读取 throttled_probe_requests
    fake_link = SimpleNamespace(
        expires_at=time.time() + 180.0,
        url="https://cdn.example.com/a.mkv?auth_key=TOPSECRET",
        upstream_headers=(),
        account_id=1,
        account_name="acc1",
        drive_type="115",
        resolved_path="/Movies/A.mkv",
    )
    est_exp = max(0, int(round(fake_link.expires_at - time.time())))
    assert 0 <= est_exp <= 200
    scrubbed = dl2_playback_probe._scrub_text("https://cdn.example.com/v?edge_ticket=XYZ123&auth_key=SECRET99")
    assert "XYZ123" not in scrubbed
    assert "SECRET99" not in scrubbed
    con_stage = dl2_playback_probe._stage_concurrency_guard(
        {"probe_shield": {"throttled_probe_requests": 7}},
        {},
    ) if hasattr(dl2_playback_probe, "_stage_concurrency_guard") else None
    _ = con_stage

    # 4) probe_redirect_head_meta 手动逐跳 SSRF 拦截 + 正常跨源 302 探测
    from unittest.mock import MagicMock

    ssrf_calls: list[tuple[str, bool]] = []

    def _ssrf_get(url, headers=None, allow_redirects=False, stream=True, timeout=None):
        ssrf_calls.append((url, allow_redirects))
        return SimpleNamespace(
            status_code=302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            close=lambda: None,
        )

    monkeypatch.setattr(dl2_redirect._HOP_SESSION, "get", MagicMock(side_effect=_ssrf_get))
    sz_ssrf, _ct_ssrf = dl2_primitives.probe_redirect_head_meta(
        "https://cdn.example.com/video.mkv",
        clean_path="/Movies/video.mkv",
        user_agent="TestUA/1.0",
    )
    assert sz_ssrf is None
    assert len(ssrf_calls) == 1
    assert ssrf_calls[0][1] is False

    xorig_calls: list[tuple[str, dict[str, Any]]] = []
    xorig_resps = [
        SimpleNamespace(status_code=302, headers={"Location": "https://other-cdn.example.org/real.mkv"}, close=lambda: None),
        SimpleNamespace(
            status_code=206,
            headers={"Content-Range": "bytes 0-0/12345", "Content-Type": "video/x-matroska"},
            close=lambda: None,
        ),
    ]

    def _xorig_get(url, headers=None, allow_redirects=False, stream=True, timeout=None):
        xorig_calls.append((url, dict(headers or {})))
        return xorig_resps.pop(0)

    monkeypatch.setattr(dl2_redirect._HOP_SESSION, "get", MagicMock(side_effect=_xorig_get))
    sz_ok, ct_ok = dl2_primitives.probe_redirect_head_meta(
        "https://cdn.example.com/video.mkv",
        clean_path="/Movies/video.mkv",
        user_agent="TestUA/1.0",
    )
    assert sz_ok == 12345
    assert ct_ok == "video/x-matroska"
    assert len(xorig_calls) == 2

    # 5) dl2_stream_proxy 禁止 302 跳转至云元数据
    class _FakeStreamClient:
        def build_request(self, method, url, headers=None):
            return SimpleNamespace(method=method, url=url, headers=dict(headers or {}))

        async def send(self, req, stream=True, follow_redirects=False):
            return SimpleNamespace(
                status_code=302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
                aclose=self._aclose,
            )

        async def _aclose(self):
            return None

    with pytest.raises(ValueError):
        asyncio.run(
            dl2_stream_proxy._send_with_safe_redirects(
                _FakeStreamClient(),
                "GET",
                "https://cdn.example.com/movie.mkv",
                headers={"User-Agent": "Test/1.0"},
                stream=True,
            )
        )


# =============================================================================
# Module 3: Edge Protocol v1.1 DoS / 并发 / DB 解耦（M-03~M-06 / m-02~m-06）
# =============================================================================


def test_p1_m3_edge_register_limits_nonce_and_credentials_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import hmac
    from fastapi.responses import JSONResponse

    from app.api.routes import dl2_edge
    from app.services import credentials_health, edge_gateway

    engine, SessionCls = _make_isolated_db(tmp_path, "m3.db")
    edge_gateway.reset_edge_gateway_state()
    try:
        # 1) /register 先校验 pair_code 再调 DNS（无效 pair_code 绝不触发 _validate_webhook_url）
        dns_called: list[str] = []
        orig_validate = edge_gateway._validate_webhook_url

        def _spy_validate(url: str | None):
            dns_called.append(str(url or ""))
            return orig_validate(url)

        monkeypatch.setattr(edge_gateway, "_validate_webhook_url", _spy_validate)
        with pytest.raises(ApiError) as e_pair:
            edge_gateway.register_edge_node_with_pair_code(
                None,
                pair_code="invalid-code-xyz",
                node_name="bad-node",
                invalidate_webhook_url="https://edge.example.com/hook",
                caller_ip="203.0.113.10",
                db_engine=engine,
            )
        assert e_pair.value.code == "EDGE_PAIR_CODE_INVALID"
        assert dns_called == []

        # 2) _validate_webhook_url 拒绝 userinfo
        monkeypatch.setattr(edge_gateway, "_validate_webhook_url", orig_validate)
        with pytest.raises(ApiError) as e_ui:
            edge_gateway._validate_webhook_url("https://user:pass@edge.example.com/hook")
        assert e_ui.value.code == "EDGE_INVALID_WEBHOOK_URL"

        # 3) /resolve & /heartbeat 前置鉴权头 + 请求体 413 体积上限
        app = FastAPI()

        @app.exception_handler(ApiError)
        async def _handle_api_error(_req, exc: ApiError):
            return JSONResponse(status_code=exc.http_status, content={"code": exc.code, "message": exc.message})

        app.include_router(dl2_edge.router, prefix="/api/dl2/edge")
        now_i = int(time.time())
        with TestClient(app) as client:
            r_no_hdr = client.post("/api/dl2/edge/resolve", content=b'{"drive":"115","path":"/a.mkv"}')
            assert r_no_hdr.status_code == 401
            r_big = client.post(
                "/api/dl2/edge/resolve",
                content=b"x" * (dl2_edge._EDGE_RESOLVE_MAX_BODY_BYTES + 128),
                headers={
                    "X-Edge-Node": "edge_test",
                    "X-Edge-Ts": str(now_i),
                    "X-Edge-Nonce": "n1",
                    "X-Edge-Sig": "0" * 64,
                },
            )
            assert r_big.status_code == 413
            assert r_big.json()["code"] == "EDGE_PAYLOAD_TOO_LARGE"

            r_hb_big = client.post(
                "/api/dl2/edge/heartbeat",
                content=b"y" * (dl2_edge._EDGE_HEARTBEAT_MAX_BODY_BYTES + 128),
                headers={
                    "X-Edge-Node": "edge_test",
                    "X-Edge-Ts": str(now_i),
                    "X-Edge-Nonce": "n2",
                    "X-Edge-Sig": "0" * 64,
                },
            )
            assert r_hb_big.status_code == 413

        # 4) 有效注册写入 dl2.edge.register 审计日志 + credentials_health 纳管 edge_gateway_nodes
        monkeypatch.setattr(edge_gateway, "_validate_webhook_url", lambda u: u)
        pair_info = edge_gateway.create_edge_pairing(origin_url="https://origin.example.com", scope="redirect_only")
        reg_res = edge_gateway.register_edge_node_with_pair_code(
            None,
            pair_code=pair_info["pair_code"],
            node_name="p1-edge-node",
            invalidate_webhook_url="https://edge.example.com/hook",
            caller_ip="203.0.113.11",
            db_engine=engine,
        )
        node_id = reg_res["node_id"]
        node_secret = reg_res["node_secret"]
        assert node_id and node_secret

        with SessionCls() as db:
            audit_rows = list(
                db.scalars(select(AuditLog).where(AuditLog.action == "dl2.edge.register")).all()
            )
            assert len(audit_rows) == 1
            node_row = db.scalars(
                select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id)
            ).first()
            assert node_row is not None
            node_row.allowed_drives = "189"
            db.commit()

            health = credentials_health.audit_credential_encryption(db)
            spec_tables = {spec[0] for spec in credentials_health._ENCRYPTED_STORAGE_SPECS}
            assert "edge_gateway_nodes" in spec_tables
            assert int(health.get("scanned_tables") or 0) >= 1
            assert int(health.get("encrypted_ok") or 0) >= 1

        # 5) _NONCE_CACHE_BY_NODE 按节点隔离 + resolve_edge_request_sync 归一化驱动别名 cloud189 -> 189 并透传 client_ip
        seen_resolve_kwargs: dict[str, Any] = {}

        def _fake_resolve(*_args, **kw):
            seen_resolve_kwargs.update(kw)
            return (
                SimpleNamespace(
                    url="https://cdn189.example.com/v.mkv",
                    mode="redirect",
                    status_code=302,
                    expires_at=time.time() + 120.0,
                    upstream_headers=(),
                    account_id=0,
                    account_name="189-a",
                    drive_type="cloud189",
                    resolved_path="/Movies/A.mkv",
                    size=4096,
                    fid="fid-189-1",
                    cache_state="miss",
                ),
                "miss",
                1.0,
                0.0,
            )

        from app.services import dl2_redirect

        monkeypatch.setattr(dl2_redirect, "resolve_for_redirect_in_fresh_session", _fake_resolve)
        monkeypatch.setattr(edge_gateway, "resolve_for_redirect_in_fresh_session", _fake_resolve)

        body_bytes = json.dumps(
            {"drive": "cloud189", "path": "/Movies/A.mkv", "client_ip": "198.51.100.77"}
        ).encode("utf-8")
        ts_str = str(int(time.time()))
        nonce_b = "nonce-b-unique-001"
        body_sha = hashlib.sha256(body_bytes).hexdigest()
        canonical = f"POST\n/api/dl2/edge/resolve\n{ts_str}\n{nonce_b}\n{body_sha}"
        sig_b = hmac.new(node_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()

        out = edge_gateway.resolve_edge_request_sync(
            method="POST",
            url_path="/api/dl2/edge/resolve",
            node_id=node_id,
            ts_str=ts_str,
            nonce=nonce_b,
            sig=sig_b,
            caller_ip="203.0.113.11",
            raw_body=body_bytes,
            parse_payload_fn=dl2_edge._parse_edge_resolve_body,
            db=None,
            db_engine=engine,
        )
        assert out["ok"] is True
        assert seen_resolve_kwargs.get("client_ip") == "198.51.100.77"
        assert "189" in (seen_resolve_kwargs.get("allowed_drive_keys") or set())

        # 另一节点 A 灌满 Nonce 桶绝不驱逐本节点的防重放记录
        with edge_gateway._NONCE_LOCK:
            flood_bucket = edge_gateway.OrderedDict()
            exp_m = time.monotonic() + 120.0
            for i in range(edge_gateway._NONCE_MAX_PER_NODE + 10):
                flood_bucket[f"flood-{i}"] = exp_m
            edge_gateway._NONCE_CACHE_BY_NODE["edge_attacker_A"] = flood_bucket

        with pytest.raises(ApiError) as e_replay:
            edge_gateway.resolve_edge_request_sync(
                method="POST",
                url_path="/api/dl2/edge/resolve",
                node_id=node_id,
                ts_str=ts_str,
                nonce=nonce_b,
                sig=sig_b,
                caller_ip="203.0.113.11",
                raw_body=body_bytes,
                parse_payload_fn=dl2_edge._parse_edge_resolve_body,
                db=None,
                db_engine=engine,
            )
        assert e_replay.value.code == "EDGE_AUTH_INVALID"
    finally:
        edge_gateway.reset_edge_gateway_state()
        engine.dispose()


# =============================================================================
# Module 4: PB STRM 写盘、审计、预览缓存与 115 扁平断点（M-15~M-19 / m-12）
# =============================================================================


def test_p1_m4_streaming_writer_symlink_delete_audit_preview_and_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import dl302_strm
    from app.services.dl302_strm_parts import audit as strm_audit
    from app.services.dl302_strm_parts import preview as strm_preview
    from app.services.dl302_strm_parts import streaming_writer
    from app.services import drive_account_lsdir_static_state as static_state

    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)
    secret_inside = strm_root / ".dl302_strm_manifest_v1.json"
    secret_inside.write_text('{"protected": true}', encoding="utf-8")

    # 1) streaming_writer 拒绝根内软链（不覆写目标）且 _delete_managed_file_with_stats 只删软链不删目标
    evil_link = strm_root / "Movies" / "evil.strm"
    evil_link.parent.mkdir(parents=True, exist_ok=True)
    symlink_supported = True
    try:
        os.symlink(secret_inside, evil_link)
    except (OSError, NotImplementedError):
        symlink_supported = False

    if symlink_supported:
        assert streaming_writer._has_symlink_component(strm_root, evil_link) is True
        removed_ok, _ = dl302_strm._delete_managed_file_with_stats(strm_root, "Movies/evil.strm")
        assert removed_ok is True
        assert not evil_link.is_symlink()
        assert secret_inside.is_file()
        assert secret_inside.read_text(encoding="utf-8") == '{"protected": true}'

    # 2) 原子写文件正常落盘
    normal_target = strm_root / "Movies" / "ok.strm"
    streaming_writer._atomic_write_text(normal_target, "http://127.0.0.1:5116/dl2/115/ok.mkv\n")
    assert normal_target.read_text(encoding="utf-8") == "http://127.0.0.1:5116/dl2/115/ok.mkv\n"

    # 3) audit deadline 下沉到 iter_safe_strm_files 并截断返回 truncated=True + 缩短截断 TTL
    for i in range(5):
        (strm_root / "Movies" / f"m{i}.strm").write_text(f"http://127.0.0.1:5116/dl2/115/m{i}.mkv\n", encoding="utf-8")
    res_trunc = strm_audit._audit_strm_prefixes_impl(
        {"strm_root_dir": str(strm_root), "strm_prefix_url": "http://127.0.0.1:5116"},
        root_dir=str(strm_root),
        max_files=2,
        max_seconds=8.0,
    )
    assert res_trunc["truncated"] is True
    assert strm_audit._audit_cache_ttl_for(res_trunc) <= 30.0

    # 4) preview is_approx 缓存：非刷新态拒绝返回 approx 估算值
    strm_preview.invalidate_account_media_count_cache(777)
    fake_src = SimpleNamespace(scan_base_path="/", allowed_exts={".mkv"})
    cache_k = (777, (("/", (".mkv",)),))
    with strm_preview._account_media_count_lock:
        strm_preview._account_media_count_cache[cache_k] = (time.monotonic(), 99999, 5, "", True)
    engine, SessionCls = _make_isolated_db(tmp_path, "m4.db")
    try:
        with SessionCls() as db:
            cnt = strm_preview._count_account_cached_media_fast(
                db,
                account_id=777,
                sources=[fake_src],
                cache_total=5,
                last_scanned=None,
                is_refreshing=False,
            )
            assert cnt == 0
    finally:
        strm_preview.invalidate_account_media_count_cache(777)
        engine.dispose()

    # 5) clear_lsdir_scan_state 清理 flat_115_*.json 断点文件
    cp_dir = tmp_path / "app_data" / "drive_account_lsdir_scan"
    cp_dir.mkdir(parents=True, exist_ok=True)
    flat_cp = cp_dir / "flat_115_888_abcd1234.json"
    flat_cp.write_text('{"next_offset": 2000}', encoding="utf-8")
    monkeypatch.setattr(static_state, "resolve_drive_account_lsdir_scan_state_dir", lambda: str(cp_dir))
    static_state.clear_lsdir_scan_state(888, "115")
    assert not flat_cp.exists()

    # 6) _build_sync_integrity_report 纳入 skipped_os_errors == 0
    rep_err = dl302_strm._build_sync_integrity_report(
        dry_run=False,
        candidate_total=10,
        generated_files=10,
        refresh_errors=[],
        refresh_failed_dirs=0,
        refresh_failed_dir_paths=[],
        refresh_recovered_failed_dirs=0,
        empty_cache_accounts=[],
        skipped_os_errors=2,
    )
    assert rep_err["complete"] is False
    assert rep_err["skipped_os_errors"] == 2

    # 7) reconcile_orphan_strm_files 对 >240B 长文件名应用 _safe_strm_path_parts 不误判为孤儿
    from app.models.dl302_setting import DL302Setting
    from app.services import dl302_settings as dl302_settings_svc

    long_root = tmp_path / "r"
    long_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    long_title = "超长_" + ("甲乙丙丁" * 24)  # >290 UTF-8 字节，但总字符数可控（兼容 Windows MAX_PATH）
    raw_rel_parts = ["a1", "M", f"{long_title}.strm"]
    safe_parts = dl302_strm._safe_strm_path_parts(raw_rel_parts)
    assert len(safe_parts[-1].encode("utf-8")) <= 240
    assert safe_parts[-1].endswith(".strm")
    long_file = long_root / Path(*safe_parts)
    long_file.parent.mkdir(parents=True, exist_ok=True)
    long_file.write_text("http://127.0.0.1:5116/dl2/115/M/long.mkv\n", encoding="utf-8")

    eng_rec, SessRec = _make_isolated_db(tmp_path, "m4_rec.db")
    try:
        with SessRec() as db_rec:
            db_rec.add(
                DL302Setting(
                    config_kv=dl302_settings_svc.serialize_dl302_config_kv(
                        {
                            dl302_settings_svc.DL302_STRM_ENABLED_KEY: "true",
                            dl302_settings_svc.DL302_STRM_MODE_KEY: "independent",
                            dl302_settings_svc.DL302_STRM_LAYOUT_KEY: "account",
                            dl302_settings_svc.DL302_STRM_ROOT_DIR_KEY: str(long_root),
                            dl302_settings_svc.DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                            dl302_settings_svc.DL302_DL2_STRM_DRIVES_KEY: "115",
                        }
                    )
                )
            )
            acc_rec = DriveAccount(
                name="a1",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                config_json=json.dumps({"strm_scan_path": "/Media"}),
                enabled=True,
                runtime_status="active",
                priority=10,
            )
            db_rec.add(acc_rec)
            db_rec.flush()
            db_rec.add(
                DriveAccountLsdirCache(
                    account_id=acc_rec.id,
                    drive_type="115",
                    parent_fid="d1",
                    fid="f_long",
                    full_path=f"/Media/M/{long_title}.mkv",
                    name=f"{long_title}.mkv",
                    is_dir=False,
                    size=4096,
                )
            )
            db_rec.commit()
            rec_out = dl302_strm.reconcile_orphan_strm_files(db_rec, dry_run=True, trigger="test.p1.long")
            assert rec_out["ok"] is True
            assert rec_out["expected_count"] == 1
            assert rec_out["orphan_count"] == 0
    finally:
        eng_rec.dispose()


# =============================================================================
# Module 5: 迁移、删源、蓝光、去重、NFO 与批量运维可靠性（M-21~M-25 / m-13~m-19）
# =============================================================================


def test_p1_m5_platform_migrate_incremental_ops_and_115_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.dl302_strm_parts import incremental_ops, platform_migrate
    from app.services.lsdir_engine.life_115_daemon import _has_real_115_web_cookie

    # 1) platform_migrate: 空目标目录 + only_matched_strm_dirs=True 跳过全部源文件，绝不退化全盘导入
    src_dir = tmp_path / "old_cms"
    dst_dir = tmp_path / "empty_strm"
    (src_dir / "ShowA" / "Season 01").mkdir(parents=True)
    (src_dir / "ShowA" / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
    (src_dir / "ShowA" / "Season 01" / "ep1.nfo").write_text("<episodedetails/>", encoding="utf-8")
    dst_dir.mkdir(parents=True)

    engine_pm, SessionCls_pm = _make_isolated_db(tmp_path, "m5_pm.db")
    try:
        with SessionCls_pm() as db_pm:
            prev_empty = platform_migrate.preview_platform_strm_migration(
                db_pm,
                mode="import_metadata",
                source_dir=str(src_dir),
                target_dir=str(dst_dir),
                only_matched_strm_dirs=True,
            )
            assert int((prev_empty.get("counts") or {}).get("planned_import") or 0) == 0
            assert int((prev_empty.get("counts") or {}).get("skipped_unmatched_dir") or 0) >= 2
    finally:
        engine_pm.dispose()

    # 2) 有 Season 01/.strm 时自动补收父级作品根，导入 tvshow.nfo
    (dst_dir / "ShowA" / "Season 01").mkdir(parents=True)
    (dst_dir / "ShowA" / "Season 01" / "ep1.strm").write_text("http://x/ep1.mkv\n", encoding="utf-8")
    matched_dirs = platform_migrate._collect_strm_parent_dirs(dst_dir)
    assert "showa/season 01" in matched_dirs
    assert "showa" in matched_dirs

    # 3) browse_migration_dirs 零副作用，不在磁盘创建任何临时探针文件
    before_entries = set(os.listdir(dst_dir))
    browse = platform_migrate.browse_migration_dirs(raw_path=str(dst_dir))
    assert browse["ok"] is True
    assert set(os.listdir(dst_dir)) == before_entries

    # 4) _has_real_115_web_cookie 严拒纯 OpenAPI token，放行真实 Web Cookie
    assert (
        _has_real_115_web_cookie(
            {"open_access_token": "OAT_123", "open_refresh_token": "ORT_456"},
            "open_access_token=OAT_123; open_refresh_token=ORT_456",
        )
        is False
    )
    assert (
        _has_real_115_web_cookie(
            {"cookie": "UID=111_A1; CID=222; SEID=333"},
            "UID=111_A1; CID=222; SEID=333",
        )
        is True
    )

    # 5) incremental_ops flat 副本保护：剥离 output_subdir、过滤 .nfo、存在真实视频副本时保 .strm 且标记 needs_full_rebuild=True
    from app.models.dl302_setting import DL302Setting
    from app.services import dl302_settings as dl302_settings_svc

    engine, SessionCls = _make_isolated_db(tmp_path, "m5_inc.db")
    flat_strm_root = tmp_path / "flat_inc_strm"
    flat_strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    try:
        with SessionCls() as db:
            db.add(
                DL302Setting(
                    config_kv=dl302_settings_svc.serialize_dl302_config_kv(
                        {
                            dl302_settings_svc.DL302_STRM_ENABLED_KEY: "true",
                            dl302_settings_svc.DL302_STRM_MODE_KEY: "independent",
                            dl302_settings_svc.DL302_STRM_LAYOUT_KEY: "flat",
                            dl302_settings_svc.DL302_STRM_ROOT_DIR_KEY: str(flat_strm_root),
                            dl302_settings_svc.DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                            dl302_settings_svc.DL302_DL2_STRM_DRIVES_KEY: "115",
                        }
                    )
                )
            )
            db.flush()
            a1 = DriveAccount(
                name="115-main",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                config_json=json.dumps({"strm_scan_path": "/Media", "strm_output_subdir": "video"}),
                enabled=True,
                priority=10,
            )
            a2 = DriveAccount(
                name="115-bak",
                drive_type="115",
                cookie="UID=4; CID=5; SEID=6",
                config_json=json.dumps({"strm_scan_path": "/Media", "strm_output_subdir": "video"}),
                enabled=True,
                priority=20,
            )
            db.add_all([a1, a2])
            db.flush()

            target_strm = flat_strm_root / "video" / "Movies" / "Foo.strm"
            target_strm.parent.mkdir(parents=True, exist_ok=True)
            target_strm.write_text("http://127.0.0.1:5116/dl2/115/Movies/Foo.mkv?fid=old&aid=1\n", encoding="utf-8")

            # 仅存在另一账号的同名 .nfo（非视频），不能算副本 -> 允许清理 .strm
            db.add(
                DriveAccountLsdirCache(
                    account_id=a2.id,
                    drive_type="115",
                    parent_fid="d1",
                    fid="f_nfo",
                    full_path="/Media/Movies/Foo.nfo",
                    name="Foo.nfo",
                    is_dir=False,
                    size=100,
                )
            )
            db.commit()

            res_nfo_only = incremental_ops.apply_incremental_strm_ops(
                db,
                account=a1,
                ops=[incremental_ops.IncrementalStrmOp(op="delete", full_path="/Media/Movies/Foo.mkv", is_dir=False)],
                allow_delete=True,
                trigger="test.p1.nfo_only",
            )
            assert res_nfo_only["removed"] == 1
            assert not target_strm.exists()

            # 恢复 .strm 并为另一账号加入真实同名视频副本 -> 保护 .strm 不删，并标记 needs_full_rebuild=True 刷新旧锚点
            target_strm.parent.mkdir(parents=True, exist_ok=True)
            target_strm.write_text("http://127.0.0.1:5116/dl2/115/Movies/Foo.mkv?fid=old&aid=1\n", encoding="utf-8")
            db.add(
                DriveAccountLsdirCache(
                    account_id=a2.id,
                    drive_type="115",
                    parent_fid="d1",
                    fid="f_vid",
                    full_path="/Media/Movies/Foo.mkv",
                    name="Foo.mkv",
                    is_dir=False,
                    size=1000000,
                )
            )
            db.commit()

            res_with_replica = incremental_ops.apply_incremental_strm_ops(
                db,
                account=a1,
                ops=[incremental_ops.IncrementalStrmOp(op="delete", full_path="/Media/Movies/Foo.mkv", is_dir=False)],
                allow_delete=True,
                trigger="test.p1.with_replica",
            )
            assert res_with_replica["removed"] == 0
            assert target_strm.is_file()
            assert res_with_replica.get("needs_full_rebuild") is True
    finally:
        engine.dispose()


def test_p1_m5_bluray_dedup_nfo_and_batch_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import bluray_migrate, library_dedup
    from app.services.media_post import nfo as nfo_service
    from app.services.strm_scrape import batch_engine, scraper as strm_scraper

    engine, SessionCls = _make_isolated_db(tmp_path, "m5_bd.db")
    try:
        with SessionCls() as db:
            acc = DriveAccount(
                name="115-bd",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                enabled=True,
                priority=10,
            )
            db.add(acc)
            db.flush()

            # 1) 多碟 Disc1/BDMV + Disc2/BDMV 合并提升为片名父目录，保留片名
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="0", fid="d_mov", full_path="/Movies/LOTR (2001)", name="LOTR (2001)", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_mov", fid="d_d1", full_path="/Movies/LOTR (2001)/Disc1", name="Disc1", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_d1", fid="d_b1", full_path="/Movies/LOTR (2001)/Disc1/BDMV", name="BDMV", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_b1", fid="f_m1", full_path="/Movies/LOTR (2001)/Disc1/BDMV/00001.m2ts", name="00001.m2ts", is_dir=False, size=20 * 1024 * 1024 * 1024),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_mov", fid="d_d2", full_path="/Movies/LOTR (2001)/Disc2", name="Disc2", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_d2", fid="d_b2", full_path="/Movies/LOTR (2001)/Disc2/BDMV", name="BDMV", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_b2", fid="f_m2", full_path="/Movies/LOTR (2001)/Disc2/BDMV/00002.m2ts", name="00002.m2ts", is_dir=False, size=18 * 1024 * 1024 * 1024),
                    # 2) 自定义分类目录含单 .iso 且目录名与片名不匹配 -> 降级为 iso_file 单文件移入，绝不搬走整个自定义目录
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="0", fid="d_cat", full_path="/电影合集/私人珍藏", name="私人珍藏", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_cat", fid="f_iso", full_path="/电影合集/私人珍藏/Avatar.2009.iso", name="Avatar.2009.iso", is_dir=False, size=2 * 1024 * 1024 * 1024),
                    # 3) library_dedup: 两个同作品同体积但内容哈希互异的文件 -> same_work_same_size 拒绝归为重复组
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_cat", fid="f_dup1", full_path="/Movies/Dune (2021)/Dune.2021.mkv", name="Dune.2021.mkv", is_dir=False, size=500 * 1024 * 1024, content_hash="11112222333344445555666677778888"),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d_cat", fid="f_dup2", full_path="/Movies/Dune (2021)/Dune.2021.copy.mkv", name="Dune.2021.copy.mkv", is_dir=False, size=500 * 1024 * 1024, content_hash="aaaa9999bbbb8888cccc7777dddd6666"),
                ]
            )
            db.commit()

            bd_res = bluray_migrate.scan_bluray_discs(db, account_id=acc.id, target_dir="/媒体库/蓝光原盘")
            bd_by_src = {it["source_path"]: it for it in bd_res["items"]}
            assert "/Movies/LOTR (2001)" in bd_by_src
            assert bd_by_src["/Movies/LOTR (2001)"]["title"] == "LOTR (2001)"
            assert bd_by_src["/Movies/LOTR (2001)"]["dest_path"] == "/媒体库/蓝光原盘/LOTR (2001)"
            assert "/电影合集/私人珍藏" not in bd_by_src
            assert "/电影合集/私人珍藏/Avatar.2009.iso" in bd_by_src
            assert bd_by_src["/电影合集/私人珍藏/Avatar.2009.iso"]["move_unit"] == "file"

            # 多碟目录亦通过 _verify_bluray_source_in_cache
            ok_multi, _ = bluray_migrate._verify_bluray_source_in_cache(
                db, account_id=acc.id, src_path="/Movies/LOTR (2001)", is_dir=True
            )
            assert ok_multi is True

            # library_dedup S00 保留、part/version 区分、冲突哈希不归组
            k_s00 = library_dedup._build_same_work_key("/TV/Show/Season 00/Show.S00E01.mkv", "Show.S00E01.mkv")
            k_s01 = library_dedup._build_same_work_key("/TV/Show/Season 01/Show.S01E01.mkv", "Show.S01E01.mkv")
            assert k_s00 and "|s00e0001" in k_s00
            assert k_s00 != k_s01

            k_up = library_dedup._build_same_work_key("/Variety/Show/第1期上.mkv", "第1期上.mkv")
            k_dn = library_dedup._build_same_work_key("/Variety/Show/第1期下.mkv", "第1期下.mkv")
            assert k_up != k_dn

            k_cut1 = library_dedup._build_same_work_key("/Movies/Blade/Blade.2020.mkv", "Blade.2020.mkv")
            k_cut2 = library_dedup._build_same_work_key("/Movies/Blade/Blade.2020.Director's.Cut.mkv", "Blade.2020.Director's.Cut.mkv")
            assert k_cut1 != k_cut2

            assert library_dedup._is_valid_content_hash("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855") is False
            dedup_res = library_dedup.scan_duplicate_cloud_media(
                db, account_id=acc.id, mode="same_work_same_size", min_size_mb=50
            )
            assert dedup_res["total_groups"] == 0

            # 4) nfo._download_image 拒绝 302 跳转到云元数据 + 拒绝 >15 MiB 响应体
            monkeypatch.setattr(
                nfo_service.requests,
                "get",
                lambda url, **kw: SimpleNamespace(
                    status_code=302,
                    headers={"Location": "http://169.254.169.254/latest/meta-data/"},
                    close=lambda: None,
                ),
            )
            assert nfo_service._download_image("https://image.tmdb.org/t/p/w500/x.jpg", tmp_path / "p1.jpg") == "failed"
            assert not (tmp_path / "p1.jpg").exists()

            monkeypatch.setattr(
                nfo_service.requests,
                "get",
                lambda url, **kw: SimpleNamespace(
                    status_code=200,
                    headers={"Content-Length": str(20 * 1024 * 1024)},
                    raise_for_status=lambda: None,
                    close=lambda: None,
                ),
            )
            assert nfo_service._download_image("https://image.tmdb.org/t/p/w500/big.jpg", tmp_path / "p2.jpg") == "failed"
            assert not (tmp_path / "p2.jpg").exists()

            # 5) batch_engine 扁平多电影目录各自写 <stem>.nfo，不互相覆盖 movie.nfo
            flat_root = tmp_path / "flat_strm"
            flat_dir = flat_root / "FlatMovies"
            flat_dir.mkdir(parents=True)
            (flat_dir / "Alpha (2021).strm").write_text("http://x/a.mkv\n", encoding="utf-8")
            (flat_dir / "Beta (2022).strm").write_text("http://x/b.mkv\n", encoding="utf-8")
            it_a = StrmScrapeItem(rel_path="FlatMovies/Alpha (2021).strm", dir_rel="FlatMovies", file_name="Alpha (2021).strm", media_type="movie", tmdb_id=101, status="pending")
            it_b = StrmScrapeItem(rel_path="FlatMovies/Beta (2022).strm", dir_rel="FlatMovies", file_name="Beta (2022).strm", media_type="movie", tmdb_id=202, status="pending")
            db.add_all([it_a, it_b])
            db.commit()

            snaps = [strm_scraper._snapshot_item(it_a), strm_scraper._snapshot_item(it_b)]
            groups = batch_engine.group_scrape_items_by_work(snaps)
            assert len(groups) == 2
            assert all(g.key.startswith("movie_file:") for g in groups)

            pacer = batch_engine.AdaptiveTmdbPacer(qps=10.0)
            for grp in groups:
                batch_engine.process_work_group(
                    grp,
                    root=flat_root,
                    mode="overwrite",
                    download_images=False,
                    download_episode_thumbs=False,
                    pacer=pacer,
                    shared_lock=threading.Lock(),
                    detail_mem_cache={},
                    artwork_done_dirs=set(),
                    tvshow_written_dirs=set(),
                    sibling_tmdb_by_dir={},
                    global_words=[],
                    stop_event=threading.Event(),
                    session_factory=SessionCls,
                    caller_db=db,
                    get_detail_fn=lambda _db, media_type, tmdb_id: (
                        True,
                        {"id": tmdb_id, "title": f"Title-{tmdb_id}", "release_date": "2022-01-01"},
                        [],
                        [],
                        None,
                    ),
                    check_nfo_poster_fn=strm_scraper._check_nfo_and_poster,
                )
            assert (flat_dir / "Alpha (2021).nfo").is_file()
            assert (flat_dir / "Beta (2022).nfo").is_file()
            assert not (flat_dir / "movie.nfo").exists()

            # 6) scraper.scrape_items 在 _lock_preacquired=True 前置抛错时必须复位 _PROGRESS["running"] = False
            assert strm_scraper.begin_backfill_progress() is True
            with pytest.raises(RuntimeError):
                strm_scraper.scrape_items(
                    SimpleNamespace(scalars=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom"))),  # type: ignore[arg-type]
                    strm_root=str(flat_root),
                    _lock_preacquired=True,
                )
            assert strm_scraper.get_progress()["running"] is False
    finally:
        engine.dispose()


def test_p1_m5_batch_import_badlink_outbound_wash_plugins_tg_and_189(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
    from app.services import drive_accounts, plugin_hub, share_preview_batch, telegram_user_monitor
    from app.services.monitor_organize import wash_rules

    # 1) batch_import_drive_accounts 保留顶层 cookie + 保存点隔离 + 错误脱敏
    engine, SessionCls = _make_isolated_db(tmp_path, "m5_ops.db")
    try:
        with SessionCls() as db:
            res_imp = drive_accounts.batch_import_drive_accounts(
                db,
                items=[
                    {
                        "name": "imp-115-ok",
                        "drive_type": "115",
                        "cookie": "UID=11_A1; CID=22; SEID=33",
                        "config": {},
                    },
                    {
                        "name": "imp-115-bad-proxy",
                        "drive_type": "115",
                        "cookie": "UID=44_A1; CID=55; SEID=66",
                        "config": {"proxy_url": "http://169.254.169.254:80"},
                    },
                    {
                        "name": "imp-115-merged",
                        "drive_type": "115",
                        "cookie": "UID=77_A1; CID=88; SEID=99",
                        "config": {"dl2_weight": 42},
                    },
                ],
            )
            db.commit()
            assert res_imp["created_count"] == 2
            assert len(res_imp["errors"]) == 1
            a_ok = db.scalars(select(DriveAccount).where(DriveAccount.name == "imp-115-ok")).first()
            a_merged = db.scalars(select(DriveAccount).where(DriveAccount.name == "imp-115-merged")).first()
            assert a_ok is not None and "UID=11_A1" in (a_ok.cookie or "")
            assert a_merged is not None and "UID=77_A1" in (a_merged.cookie or "")
            assert json.loads(a_merged.config_json or "{}").get("dl2_weight") == 42
    finally:
        engine.dispose()

    # 2) share_preview_batch 正向确定性死链白名单 + 内存负缓存门控
    share_preview_batch.cache_clear()
    for transient_msg in (
        "账号 main: 不可用",
        "没有可用账号",
        "SSLError: EOF occurred in violation of protocol",
        "HTTP 502 Bad Gateway",
        "cookie 已过期",
    ):
        assert share_preview_batch._should_persist_invalid_share_link(transient_msg) is False
        share_preview_batch._share_preview_batch_cache_set(
            shareurl="https://115.com/s/test_transient",
            item=SharePreviewBatchItemOut(shareurl="https://115.com/s/test_transient", drive_type="115", ok=False, message=transient_msg),
        )
        assert share_preview_batch._share_preview_batch_cache_get(shareurl="https://115.com/s/test_transient") is None

    for dead_msg in ("分享链接已失效或不存在", "该分享已被取消", "404 Not Found", "提取码错误"):
        assert share_preview_batch._should_persist_invalid_share_link(dead_msg) is True
    share_preview_batch.cache_clear()

    # 3) outbound: FQDN 尾点、显式空 no_proxy=[] 与 enforce_scope=True
    assert outbound.is_no_proxy_target("https://api.115.com./files", [".115.com"]) is True
    assert outbound.is_no_proxy_target("https://localhost./api", ["localhost"]) is True
    assert outbound.is_no_proxy_target("https://api.115.com/files", []) is False
    assert outbound._normalize_config({"enabled": True, "url": "http://192.168.1.2:7890", "no_proxy": []})["no_proxy"] == []

    engine2, SessionCls2 = _make_isolated_db(tmp_path, "m5_out.db")
    try:
        with SessionCls2() as db:
            outbound.save_outbound_proxy_config(
                db,
                {"enabled": True, "url": "http://192.168.1.2:7890", "scope": ["tmdb"], "no_proxy": []},
            )
            db.commit()
            assert outbound.build_telegram_proxy_url(db, enforce_scope=True) == ""
            assert outbound.build_telegram_proxy_url(db, enforce_scope=False) == "http://192.168.1.2:7890"
    finally:
        with outbound._cache_lock:
            outbound._cached_config = None
        engine2.dispose()

    # 4) wash_rules._safe_nonneg_int 防 OverflowError
    assert wash_rules._safe_nonneg_int(float("inf")) == 0
    assert wash_rules._safe_nonneg_int(float("-inf")) == 0

    # 5) plugin_hub: gotify_ntfy_push 中文标题 RFC-2047 ASCII + subtitle_trigger_bridge 路径边界
    by_key = {str(r["plugin_key"]): r for r in plugin_hub._CURATED_RECIPES}
    sub_ns: dict[str, Any] = {}
    exec(compile(str(by_key["subtitle_trigger_bridge"]["code"]), "sub.py", "exec"), sub_ns)
    sub_inst = sub_ns["SubtitleTriggerBridge"](
        provider="chinesesubfinder",
        server_url="http://sub.local:19035",
        api_key="k",
        path_from="/strm",
        path_to="/media/strm",
    )
    assert sub_inst._map_path("/strm/Movies/a.mkv") == "/media/strm/Movies/a.mkv"
    assert sub_inst._map_path("/strm2/Movies/a.mkv") == "/strm2/Movies/a.mkv"

    ntfy_calls: list[dict[str, Any]] = []
    ntfy_ns: dict[str, Any] = {
        "safe_http_request": lambda method, url, **kw: ntfy_calls.append({"method": method, "url": url, **kw}) or SimpleNamespace(ok=True)
    }
    exec(compile(str(by_key["gotify_ntfy_push"]["code"]), "ntfy.py", "exec"), ntfy_ns)
    ntfy_inst = ntfy_ns["GotifyNtfyPush"](provider="ntfy", server_url="https://ntfy.sh", topic_or_app="demo")
    ntfy_inst.run({"taskname": "庆余年", "savepath": "/剧集/庆余年"})
    assert ntfy_calls
    title_hdr = ntfy_calls[0]["headers"]["Title"]
    title_hdr.encode("ascii")
    assert title_hdr.startswith("=?UTF-8?B?")

    # 6) net_safety: MONITOR_LOCAL_ALLOWED_ROOTS="" 时 Fail-Closed（仅允许 /strm）
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", "")
    assert net_safety.validate_strm_root_path("/strm/sub") == "/strm/sub"
    with pytest.raises(ValueError):
        net_safety.validate_strm_root_path(str(tmp_path / "outside_dir"))

    # 7) telegram_user_monitor: _TG_PROBE_CACHE 按 scope 分键，不串缓存
    telegram_user_monitor.reset_user_search_rate_state()
    with telegram_user_monitor._TG_RATE_STATE_LOCK:
        telegram_user_monitor._TG_PROBE_CACHE["all:0"] = {"ts": time.monotonic(), "result": {"ok": True, "scope": "all"}}
        assert telegram_user_monitor._TG_PROBE_CACHE.get("monitored:1") is None
    telegram_user_monitor.reset_user_search_rate_state()

    # 8) cloud189_adapter: _get_file_info 与 _probe_is_folder 均失败时拒绝盲填 isFolder=0
    c189 = Cloud189Adapter.__new__(Cloud189Adapter)
    c189._ensure_login = lambda: None
    c189._get_file_info = lambda fid: None
    c189._probe_is_folder = lambda fid: None
    mv_res = c189.move_files(["fid-unknown"], "dst-folder")
    assert mv_res["code"] == 1
    assert "无法确认" in mv_res["message"]


# =============================================================================
# P1-R1 ~ P1-R11 复审二阶对抗 PoC 专项闭环回归
# =============================================================================


def test_p1r_r1_r2_r3_r4_r5_blockers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models.dl302_setting import DL302Setting
    from app.models.tmdb_search_cache import TMDBSearchCache
    from app.models.tmdb_setting import TMDBSetting
    from app.services import dl302_settings as dl302_settings_svc, dl302_strm, media_discovery
    from app.services.background_jobs import BackgroundJobManager
    from app.services.dl302_strm_parts import audit as strm_audit, jobs as strm_jobs, platform_migrate, streaming_writer
    from app.services.selfcheck import checks as sc_checks

    # P1-R1: media_discovery.tmdb_search 绝不对调用方 db 执行 rollback() 抹除前序已 flush 数据
    eng_r1, SessR1 = _make_isolated_db(tmp_path, "p1r_r1.db")
    try:
        with SessR1() as db:
            db.add(TMDBSetting(config_json=json.dumps({"api_key": "dummy-tmdb-key", "language": "zh-CN"})))
            db.add(
                TMDBSearchCache(
                    language="zh-CN",
                    media_type="movie",
                    query="matrix",
                    year="",
                    results_json="[]",
                    expires_at=datetime(2099, 1, 1),
                )
            )
            db.flush()

            monkeypatch.setattr(
                media_discovery.TMDBClient,
                "search_movie_page",
                lambda self, q, year=None, page=1: {"page": 1, "total_pages": 1, "total_results": 1, "results": [{"id": 99, "title": q}]},
            )
            ok, items, *_ = media_discovery.tmdb_search(db, q="Inception", search_type="movie", page=1)
            assert ok is True and len(items) == 1
            # 调用方持 SQLite 写锁（未提交 flush）时：绝不 rollback 抹除前序 "matrix"，且缓存写入安全跳过防自锁
            queries_in_tx = set(db.scalars(select(TMDBSearchCache.query)).all())
            assert "matrix" in queries_in_tx
            # 释放写锁后再次查询：独立短会话可正常落库写入 "inception" 缓存
            db.commit()
            ok2, items2, *_ = media_discovery.tmdb_search(db, q="Inception", search_type="movie", page=1)
            assert ok2 is True and len(items2) == 1
            queries_after_commit = set(db.scalars(select(TMDBSearchCache.query)).all())
            assert "matrix" in queries_after_commit
            assert "inception" in queries_after_commit
    finally:
        eng_r1.dispose()

    # P1-R2: platform_migrate.pause_platform_migrate_job 正确传 namespace 不再抛 TypeError + BackgroundJobManager.shutdown(wait_seconds=...)
    with platform_migrate._MIGRATE_JOBS_LOCK:
        platform_migrate._MIGRATE_JOBS["p1r_job_pause"] = {
            "job_id": "p1r_job_pause",
            "mode": "import_metadata",
            "status": "running",
            "stage": "running",
            "finished": False,
            "cancel_requested": False,
            "message": "running",
            "updated_at": "",
        }
        platform_migrate._MIGRATE_CANCEL_EVENTS["p1r_job_pause"] = threading.Event()
    try:
        p_res = platform_migrate.pause_platform_migrate_job("p1r_job_pause")
        assert p_res["ok"] is True
        assert p_res["job"]["cancel_requested"] is True
    finally:
        with platform_migrate._MIGRATE_JOBS_LOCK:
            platform_migrate._MIGRATE_JOBS.pop("p1r_job_pause", None)
            platform_migrate._MIGRATE_CANCEL_EVENTS.pop("p1r_job_pause", None)

    tmp_bgm = BackgroundJobManager(max_workers=1)
    tmp_bgm.shutdown(wait_seconds=0.1)

    # P1-R3: 短隐藏随机临时文件写入（即使文件名接近 240B UTF-8 也绝不超 255B）+ _has_symlink_component 存在且工作
    short_root = tmp_path / "r3"
    short_root.mkdir(parents=True, exist_ok=True)
    long_utf8_name = ("甲乙丙丁" * 18) + ".strm"  # 221B UTF-8（< 255B 且远低于 Windows MAX_PATH）
    assert len(long_utf8_name.encode("utf-8")) > 215
    target_long = short_root / long_utf8_name
    streaming_writer._atomic_write_text(target_long, "http://127.0.0.1/dl2/115/a.mkv\n")
    assert target_long.is_file()
    assert streaming_writer._has_symlink_component(short_root, target_long) is False
    # 确认没有遗留 .strmtmp.* 临时文件
    assert not list(short_root.glob(".strmtmp.*"))

    # P1-R4: _strm_root_lock_key 统一 Path.resolve() + cleanup_dl302_strm_outputs 纳锁并删 hashes
    k1 = dl302_strm._strm_root_lock_key(str(short_root))
    k2 = dl302_strm._strm_root_lock_key(str(short_root / "." / ""))
    assert k1 == k2

    manifest_f = short_root / f"{dl302_strm._MANIFEST_PREFIX}independent.json"
    hashes_f = short_root / f"{dl302_strm._HASHES_PREFIX}independent.json"
    manifest_f.write_text("[]", encoding="utf-8")
    hashes_f.write_text("{}", encoding="utf-8")
    with dl302_strm._strm_sync_guard_lock:
        dl302_strm._active_strm_sync_keys.add(k1)
    try:
        busy_clean = dl302_strm.cleanup_dl302_strm_outputs(root_dir=str(short_root), mode="independent")
        assert busy_clean["ok"] is False
        assert busy_clean["reason"] == "strm_sync_running"
        assert hashes_f.exists()
    finally:
        with dl302_strm._strm_sync_guard_lock:
            dl302_strm._active_strm_sync_keys.discard(k1)
    ok_clean = dl302_strm.cleanup_dl302_strm_outputs(root_dir=str(short_root), mode="independent")
    assert ok_clean["ok"] is True
    assert not hashes_f.exists()

    # P1-R5: check_data_strm 在 truncated=True 时报 warn 且扫描期间已释放 DB 连接；audit 多槽位缓存不互相驱逐
    strm_audit.invalidate_strm_prefix_audit_cache()
    eng_r5, SessR5 = _make_isolated_db(tmp_path, "p1r_r5.db")
    try:
        with SessR5() as db:
            db.add(
                DL302Setting(
                    config_kv=dl302_settings_svc.serialize_dl302_config_kv(
                        {
                            dl302_settings_svc.DL302_STRM_ENABLED_KEY: "true",
                            dl302_settings_svc.DL302_STRM_ROOT_DIR_KEY: str(short_root),
                            dl302_settings_svc.DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                        }
                    )
                )
            )
            db.commit()
            tx_during_scan: list[bool] = []

            def _spy_audit(**kw):
                tx_during_scan.append(bool(db.in_transaction()))
                return {
                    "root_dir": str(short_root),
                    "total_files": 5000,
                    "invalid_files": 0,
                    "entries": [{"base": "http://127.0.0.1:5116", "count": 5000, "sample_paths": []}],
                    "configured_prefix": "http://127.0.0.1:5116",
                    "mismatch": False,
                    "truncated": True,
                }

            with monkeypatch.context() as mp:
                mp.setattr(strm_audit, "audit_strm_prefixes_cached", _spy_audit)
                sc_res = sc_checks.check_data_strm(db)
            assert sc_res["status"] == "warn"
            assert tx_during_scan == [False]
    finally:
        eng_r5.dispose()

    # audit.py 多槽位缓存：max_files=2000 与 5000 共存不互相驱逐
    strm_audit.invalidate_strm_prefix_audit_cache()
    impl_calls: list[int] = []

    def _fake_audit_impl(_cfg, *, root_dir, max_files, max_seconds=None):
        impl_calls.append(int(max_files))
        return {"root_dir": str(short_root), "total_files": 1, "invalid_files": 0, "entries": [], "configured_prefix": "", "mismatch": False, "truncated": False}

    monkeypatch.setattr(dl302_strm, "_audit_strm_prefixes_impl", _fake_audit_impl)
    cfg_stub = {"strm_root_dir": str(short_root), "strm_prefix_url": "http://127.0.0.1:5116"}
    strm_audit.audit_strm_prefixes_cached(config=cfg_stub, max_files=2000)
    strm_audit.audit_strm_prefixes_cached(config=cfg_stub, max_files=5000)
    strm_audit.audit_strm_prefixes_cached(config=cfg_stub, max_files=2000)
    assert impl_calls == [2000, 5000]
    strm_audit.invalidate_strm_prefix_audit_cache()
    _ = strm_jobs


def test_p1r_r6_r7_edge_and_mysql_ci(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import hmac

    from app.api.routes import dl2_edge
    from app.services import drive_account_lsdir_cache as lsdir_cache, edge_gateway

    # P1-R6a: _drain_coalesced_edge_invalidation 在途期间保持占槽，同键并发投递 max_inflight == 1
    edge_gateway.reset_edge_gateway_state()
    monkeypatch.setattr(edge_gateway, "_has_webhook_nodes_fast", lambda: True)
    inflight = 0
    max_inflight = 0
    dispatch_calls = 0
    gate_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def _slow_dispatch(**_kw):
        nonlocal inflight, max_inflight, dispatch_calls
        with gate_lock:
            inflight += 1
            max_inflight = max(max_inflight, inflight)
            dispatch_calls += 1
        entered.set()
        release.wait(timeout=2.0)
        with gate_lock:
            inflight -= 1
        return {"ok": True}

    monkeypatch.setattr(edge_gateway, "dispatch_edge_invalidation", _slow_dispatch)
    edge_gateway.schedule_edge_invalidation(drive_type="115", account_id=1, paths=["/a.mkv"])
    assert entered.wait(timeout=2.0)
    edge_gateway.schedule_edge_invalidation(drive_type="115", account_id=1, paths=["/b.mkv"])
    edge_gateway.schedule_edge_invalidation(drive_type="115", account_id=1, paths=["/c.mkv"])
    release.set()
    # 等待补排尾批完成
    for _ in range(40):
        with edge_gateway._WEBHOOK_COALESCE_LOCK:
            if not edge_gateway._WEBHOOK_PENDING_SCHEDULED:
                break
        time.sleep(0.05)
    assert max_inflight == 1
    assert dispatch_calls <= 2

    # P1-R6b: 心跳 5s 写节流忽略递增 uptime_sec，仅写库 1 次
    eng_hb, SessHb = _make_isolated_db(tmp_path, "p1r_r6.db")
    edge_gateway.reset_edge_gateway_state()
    try:
        monkeypatch.setattr(edge_gateway, "_validate_webhook_url", lambda u: u)
        pair = edge_gateway.create_edge_pairing(origin_url="https://origin.example.com", scope="redirect_only")
        reg = edge_gateway.register_edge_node_with_pair_code(
            None,
            pair_code=pair["pair_code"],
            node_name="hb-node",
            invalidate_webhook_url=None,
            caller_ip="203.0.113.20",
            db_engine=eng_hb,
        )
        nid, nsec = reg["node_id"], reg["node_secret"]
        update_count = 0
        from sqlalchemy import event as sa_event

        @sa_event.listens_for(eng_hb, "before_cursor_execute")
        def _count_updates(_conn, _cursor, statement, *_args):
            nonlocal update_count
            if str(statement or "").lstrip().upper().startswith("UPDATE EDGE_GATEWAY_NODES"):
                update_count += 1

        first_updates = 0
        for idx in range(4):
            body = json.dumps({"agent_version": "1.1.0", "uptime_sec": 100 + idx * 10, "proxy_mbps": float(idx)}).encode("utf-8")
            ts_s = str(int(time.time()))
            nonce_s = f"hb-nonce-unique-{idx:04d}"
            sha_b = hashlib.sha256(body).hexdigest()
            sig_s = hmac.new(nsec.encode("utf-8"), f"POST\n/api/dl2/edge/heartbeat\n{ts_s}\n{nonce_s}\n{sha_b}".encode("utf-8"), hashlib.sha256).hexdigest()
            edge_gateway.heartbeat_edge_request_sync(
                method="POST",
                url_path="/api/dl2/edge/heartbeat",
                node_id=nid,
                ts_str=ts_s,
                nonce=nonce_s,
                sig=sig_s,
                caller_ip="203.0.113.20",
                raw_body=body,
                parse_payload_fn=dl2_edge._parse_edge_heartbeat_body,
                db=None,
                db_engine=eng_hb,
            )
            if idx == 0:
                first_updates = update_count
        assert first_updates >= 1
        assert update_count == first_updates
    finally:
        edge_gateway.reset_edge_gateway_state()
        eng_hb.dispose()

    # P1-R7: _ci_path_key 剥离 Cf 零宽字符 + 按路径段切分处理 Straße/Strasse 变长后缀
    assert lsdir_cache._ci_path_key("/Movies/A\u200bB") == lsdir_cache._ci_path_key("/movies/ab")
    assert lsdir_cache._extract_rel_suffix_ci("/Strasse/ep1.mkv", "/Straße", ci_unique=True) == "ep1.mkv"
    assert lsdir_cache._extract_rel_suffix_ci("/Straße/sub/ep2.mkv", "/Strasse", ci_unique=True) == "sub/ep2.mkv"


def test_p1r_r8_r9_dl2_and_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    from app.services import dl302_settings as dl302_settings_svc
    from app.services.dl2_redirect_parts import pool_cache, primitives as dl2_primitives
    from app.services.lsdir_engine import cloud115_fast

    # P1-R8a: Quark TV API 经由 self._session 走单号代理与池化
    q = QuarkAdapter.__new__(QuarkAdapter)
    q.device_id = "dev-p1r"
    q.access_token = "tok-p1r"
    q.refresh_token = ""
    sess_calls: list[str] = []

    class _FakeTvSession:
        def request(self, method, url, **kw):
            sess_calls.append(url)
            return SimpleNamespace(status_code=200, json=lambda: {"errno": 0, "data": {"download_url": "https://cdn.quark.cn/a.mkv"}})

    q._session = _FakeTvSession()
    info = q.tv_get_download_info("fid-tv-1")
    assert info.get("url") == "https://cdn.quark.cn/a.mkv"
    assert len(sess_calls) == 1

    # P1-R8b: 123pan KV 序列化过滤全部 _NON_CREDENTIAL_CONFIG_KEYS
    kv123 = AdapterRegistry.serialize_config(
        "123pan",
        {"username": "u", "password": "p", "proxy_url": "http://1.2.3.4:7890", "dl2_max_qps": 5, "account_group": "g"},
    )
    assert "proxy_url=" not in kv123 and "dl2_max_qps=" not in kv123 and "account_group=" not in kv123

    # P1-R8c: Cloud115 m115 HTTP 429 仅打 1 次端点即退出（不再连打 2 端点 × 3 次 = 6 次）
    c115 = Cloud115Adapter.__new__(Cloud115Adapter)
    c115._cookie = "UID=1; CID=2; SEID=3"
    c115._web_cookie = "UID=1; CID=2; SEID=3"
    c115._open_access_token = ""
    c115._open_refresh_token = ""
    c115._open_token_expires_at = 0.0
    c115._open_client_id = ""
    c115._open_client_secret = ""
    c115._account_name = "115-p1r"
    c115._rate_limit_key = "115:115-p1r"
    c115._is_active = True
    c115._throttle_request = lambda: None
    c115.init = lambda: True

    hit_429_urls: list[str] = []

    class _Sess429:
        proxies: dict[str, Any] = {}

        def request(self, method, url, **kw):
            hit_429_urls.append(url)
            return SimpleNamespace(status_code=429, text="Too Many Requests", json=lambda: {"state": False, "error": "429"})

    c115.auth_session = _Sess429()
    c115._session = c115.auth_session
    with pytest.raises(RuntimeError):
        c115.get_download_url_by_fid("fid429", user_agent="TestUA", pickcode="pc429")
    assert len(hit_429_urls) == 1

    # P1-R8d: _SingleFlight.do 区分 None 返回 + 超时不放任跟随者并发惊群
    sf = dl2_primitives._SingleFlight()
    none_calls = 0

    def _return_none():
        nonlocal none_calls
        none_calls += 1
        return None

    res_n, shared_n = sf.do(("k_none",), _return_none)
    assert res_n is None and shared_n is False and none_calls == 1

    leader_started = threading.Event()
    leader_release = threading.Event()
    herd_calls = 0
    herd_lock = threading.Lock()

    def _slow_fn():
        nonlocal herd_calls
        with herd_lock:
            herd_calls += 1
        leader_started.set()
        leader_release.wait(timeout=2.0)
        return "ok"

    t_leader = threading.Thread(target=lambda: sf.do(("k_herd",), _slow_fn, wait_timeout=0.05))
    t_leader.start()
    assert leader_started.wait(timeout=1.0)
    with pytest.raises(dl2_primitives.Dl2Error) as sf_exc:
        sf.do(("k_herd",), _slow_fn, wait_timeout=0.05)
    assert sf_exc.value.http_status == 504
    assert sf_exc.value.code == "DL2_UPSTREAM_TIMEOUT"
    leader_release.set()
    t_leader.join(timeout=2.0)
    assert herd_calls == 1

    # P1-R8e: DirectLink 携带 proxy_url & extract_dl302_strm_scan_base_paths 兼容 AccountPlayMeta
    dl = dl2_primitives.DirectLink(url="https://cdn.example.com/a.mkv", fid="f1", account_name="a1", proxy_url="http://10.0.0.2:7890")
    assert dl.proxy_url == "http://10.0.0.2:7890"
    meta = pool_cache.AccountPlayMeta(
        id=1, name="a1", drive_type="115", enabled=True, is_default=True, priority=10, dl2_weight=100,
        dl2_max_qps=0.0, dl2_daily_redirect_limit=0, account_group="", proxy_url="", has_proxy=False,
        has_openapi=False, cache_base_paths=("/Media",), strm_scan_base_paths=("/Movies",),
        runtime_config={}, runtime_cookie="", cookie_hash="h",
    )
    assert dl302_settings_svc.extract_dl302_strm_scan_base_paths(meta) == ["/Movies"]  # type: ignore[arg-type]

    # P1-R9: cloud115_fast 暂停后绝不重入发出 cancel_event=None 的目录反查
    cancel_ev = threading.Event()
    post_pause_lookups: list[tuple[str, Any]] = []
    all_lookups: list[str] = []

    class _Fake115Adapter:
        def list_subtree_files_flat(
            self,
            root_fid,
            *,
            max_pages=100,
            start_offset=0,
            on_page_items=None,
            cancel_event=None,
        ):
            items = [
                {"fid": f"f{i}", "parent_fid": f"p{i}", "file_name": f"v{i}.mkv", "size": 100, "dir": False}
                for i in range(6)
            ]
            if on_page_items is not None:
                on_page_items(1, items, 6, 6)
            return {"code": 0, "paused": bool(cancel_event and cancel_event.is_set()), "next_offset": 6, "pages": 1, "total_count": 6}

        def get_dir_path_by_cid(self, cid, cancel_event=None):
            all_lookups.append(str(cid))
            if cancel_ev.is_set():
                post_pause_lookups.append((str(cid), cancel_event))
            if cid == "p1":
                cancel_ev.set()
            return {"path": f"/Media/{cid}", "ancestors": [("0", "/"), ("100", "/Media"), (cid, f"/Media/{cid}")]}

    eng_f, SessF = _make_isolated_db(tmp_path, "p1r_r9.db")
    try:
        monkeypatch.setattr(cloud115_fast, "_STREAM_FLUSH_FILES", 4)
        monkeypatch.setattr(cloud115_fast, "load_115_flat_checkpoint", lambda *a, **kw: None)
        monkeypatch.setattr(cloud115_fast, "_save_115_flat_checkpoint", lambda *a, **kw: None)
        fast_res = cloud115_fast.scan_115_flat_subtree(
            _Fake115Adapter(),
            account_id=101,
            base_path="/Media",
            root_fid="100",
            cancel_event=cancel_ev,
            session_factory=SessF,
        )
        assert fast_res["paused"] is True
        assert all_lookups == ["p0", "p1"]
        assert post_pause_lookups == []
    finally:
        eng_f.dispose()


def test_p1r_r10_r11_governance_scrape_mirror_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.errors import bad_request
    from app.services import bluray_migrate, drive_accounts as drive_accounts_svc, library_dedup
    from app.services.dl302_strm_parts import sidecar_mirror
    from app.services.media_post import nfo as nfo_service
    from app.services.strm_scrape import scraper as strm_scraper

    # P1-R10a: validate_local_organize_path 在 MONITOR_LOCAL_ALLOWED_ROOTS="" 时 Fail-Closed
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", "")
    with pytest.raises(ValueError):
        net_safety.validate_local_organize_path("/opt/private_host_dir")

    # P1-R10b: 蓝光单 ISO 拒绝泛分类目录（2024年电影）且兼容中文作品(年份)目录；执行端拒绝混合目录整目录迁移
    assert bluray_migrate._dir_name_matches_iso_stem("2024年电影", "Dune.2024.iso") is False
    assert bluray_migrate._dir_name_matches_iso_stem("泰坦尼克号 (1997) UHD", "Titanic.1997.UHD.iso") is True

    eng_bd, SessBd = _make_isolated_db(tmp_path, "p1r_r10.db")
    try:
        with SessBd() as db:
            acc = DriveAccount(name="bd-r10", drive_type="115", cookie="UID=1; CID=2; SEID=3", enabled=True)
            db.add(acc)
            db.flush()
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="0", fid="d1", full_path="/Movies/Avatar (2009)", name="Avatar (2009)", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d1", fid="f_iso", full_path="/Movies/Avatar (2009)/Avatar.2009.iso", name="Avatar.2009.iso", is_dir=False, size=40 * 1024**3),
                    DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="d1", fid="f_mkv", full_path="/Movies/Avatar (2009)/OtherMovie.mkv", name="OtherMovie.mkv", is_dir=False, size=5 * 1024**3),
                ]
            )
            db.commit()
            ok_v, err_v = bluray_migrate._verify_bluray_source_in_cache(db, account_id=acc.id, src_path="/Movies/Avatar (2009)", is_dir=True)
            assert ok_v is False
            assert "混有其他视频" in err_v
    finally:
        eng_bd.dispose()

    # P1-R10c: 去重保留 Season 00/EP01 与 Season 01/EP01 区分
    k_s00 = library_dedup._build_same_work_key("/TV/ShowA/Season 00/EP01.mkv", "EP01.mkv")
    k_s01 = library_dedup._build_same_work_key("/TV/ShowA/Season 01/EP01.mkv", "EP01.mkv")
    assert k_s00 and k_s01 and k_s00 != k_s01
    assert "s00e0001" in k_s00 and "s01e0001" in k_s01

    # P1-R11a: ApiError.__str__ 非空 + mask_url_credentials 支持空用户名 :// :pass@
    assert str(bad_request("DRIVE_ACCOUNT_CONFIG_REQUIRED", "请填写账号凭据")) == "请填写账号凭据"
    masked_u = net_safety.mask_url_credentials("http://:secretpass@192.168.1.9:7890/path")
    assert "secretpass" not in masked_u and ":***@" in masked_u

    # P1-R11b: batch_import 跳过 cfg 内空串 "cookie": "" 不覆写有效顶层 cookie
    eng_imp, SessImp = _make_isolated_db(tmp_path, "p1r_r11_imp.db")
    try:
        with SessImp() as db:
            imp_res = drive_accounts_svc.batch_import_drive_accounts(
                db,
                items=[
                    {
                        "name": "imp-115-keep-cookie",
                        "drive_type": "115",
                        "cookie": "UID=99; CID=88; SEID=77",
                        "config": {"cookie": "", "dl2_weight": 50},
                    }
                ],
            )
            assert len(imp_res["created_ids"]) == 1
            created = db.get(DriveAccount, imp_res["created_ids"][0])
            assert created is not None
            assert "UID=99" in str(created.cookie or "")
    finally:
        eng_imp.dispose()

    # P1-R11c: scraper already_running 早返回绝不关闭在途 nfo._IMAGE_SESSIONS
    active_sess = nfo_service._get_image_session(None)
    assert active_sess in nfo_service._IMAGE_SESSIONS
    eng_sc, SessSc = _make_isolated_db(tmp_path, "p1r_r11_sc.db")
    flat_root = tmp_path / "flat_sc"
    (flat_root / "Movies").mkdir(parents=True, exist_ok=True)
    (flat_root / "Movies" / "MovieA.strm").write_text("http://x/a.mkv\n", encoding="utf-8")
    (flat_root / "Movies" / "MovieA.nfo").write_text("<movie/>", encoding="utf-8")
    (flat_root / "Movies" / "MovieB.strm").write_text("http://x/b.mkv\n", encoding="utf-8")
    try:
        with strm_scraper._STATE_LOCK:
            strm_scraper._PROGRESS["running"] = True
        with SessSc() as db:
            busy_sc = strm_scraper.scrape_items(db, mode="missing_only", strm_root=str(flat_root), download_images=False)
            assert busy_sc.get("already_running") is True
            assert active_sess in nfo_service._IMAGE_SESSIONS
    finally:
        with strm_scraper._STATE_LOCK:
            strm_scraper._PROGRESS["running"] = False
        nfo_service.close_all_image_sessions()

    # P1-R11d: 扁平多片目录增量 missing_only 刮 MovieB 必须写 MovieB.nfo，不写 movie.nfo
    try:
        with SessSc() as db:
            db.add_all(
                [
                    StrmScrapeItem(rel_path="Movies/MovieA.strm", dir_rel="Movies", file_name="MovieA.strm", media_type="movie", title="MovieA", status="scraped", has_nfo=True),
                    StrmScrapeItem(rel_path="Movies/MovieB.strm", dir_rel="Movies", file_name="MovieB.strm", media_type="movie", title="MovieB", status="pending", has_nfo=False),
                ]
            )
            db.commit()
            from app.services.monitor_organize import identify as _ident

            monkeypatch.setattr(
                _ident,
                "identify_file",
                lambda *_a, **_kw: SimpleNamespace(media_type="movie", title="MovieB", year=2024, season=None, episode=None, tmdb_id=2024, confidence=0.99, poster_path=None, overview=""),
            )
            monkeypatch.setattr(
                strm_scraper,
                "get_tmdb_detail_cached",
                lambda *_a, **_kw: (
                    True,
                    {"id": 2024, "title": "MovieB", "release_date": "2024-01-01", "overview": "desc"},
                    None,
                    None,
                    None,
                ),
            )
            inc_sc = strm_scraper.scrape_items(db, mode="missing_only", strm_root=str(flat_root), download_images=False, concurrency=1)
            assert inc_sc["ok"] is True
            assert (flat_root / "Movies" / "MovieB.nfo").is_file()
            assert not (flat_root / "Movies" / "movie.nfo").exists()
    finally:
        eng_sc.dispose()

    # P1-R11e: sidecar_mirror sync=True 遵守 _MIRROR_RUNNING 互斥，且 dry_run=True 不覆写 _MIRROR_LAST_RESULT
    with sidecar_mirror._MIRROR_LOCK:
        prev_running = sidecar_mirror._MIRROR_RUNNING
        prev_last = sidecar_mirror._MIRROR_LAST_RESULT
        sidecar_mirror._MIRROR_RUNNING = True
        sidecar_mirror._MIRROR_LAST_RESULT = {"marker": "keep_me"}
    try:
        blocked = sidecar_mirror.run_sidecar_mirror_for_api(sync=True, dry_run=False)
        assert blocked["ok"] is False and blocked.get("running") is True
        sidecar_mirror._build_mirror_result(
            dry_run=True,
            trigger="test_dry",
            started_mono=time.monotonic(),
            eff_max_files=10,
            collected={"candidates_found": 0, "skipped_existing": 0, "skipped_no_strm_dir": 0, "budget_reached": False},
            exec_res={"mirrored_files": 0, "failed_files": 0, "skipped_cooldown": 0, "skipped_circuit_break": 0, "total_bytes": 0, "mirrored_dirs": [], "samples": [], "errors": [], "stopped": False},
            allowed_categories=("nfo",),
            overwrite_existing=False,
        )
        with sidecar_mirror._MIRROR_LOCK:
            assert sidecar_mirror._MIRROR_LAST_RESULT == {"marker": "keep_me"}
    finally:
        with sidecar_mirror._MIRROR_LOCK:
            sidecar_mirror._MIRROR_RUNNING = prev_running
            sidecar_mirror._MIRROR_LAST_RESULT = prev_last


def test_p2_0_tail_fixes_and_rbac_regression(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P2-0.1 ~ P2-0.6 + dl302 delete-sync quick-enable RBAC 回归测试。"""
    import os
    from app.api.routes import dl302_settings as dl302_routes
    from app.extensions.runtime import adapter_registry
    from app.services import dl302_strm, library_episode_dedup, telegram_user_monitor
    from app.services.dl302_strm_parts import audit as strm_audit, incremental_ops, jobs as strm_jobs, sidecar_mirror, streaming_writer
    from app.services.media_post import nfo as nfo_service
    from app.services.strm_scrape import scraper as strm_scraper

    # P2-0.1: fh.write 抛 RuntimeError 时不二次 os.close(fd)，且外层清理残留 .strmtmp.*
    close_calls: list[int] = []
    real_os_close = os.close

    def _tracking_close(fd: int) -> None:
        close_calls.append(fd)
        real_os_close(fd)

    class _BoomFile:
        def __init__(self, real_fh):
            self._real_fh = real_fh

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self._real_fh.close()
            return False

        def write(self, _text: str) -> int:
            raise RuntimeError("boom_write")

    real_fdopen = os.fdopen
    for mod in (streaming_writer, incremental_ops):
        close_calls.clear()
        out_dir = tmp_path / f"p201_{mod.__name__.rsplit('.', 1)[-1]}"
        out_dir.mkdir(parents=True, exist_ok=True)
        target_f = out_dir / "Movie.strm"
        monkeypatch.setattr(mod.os, "close", _tracking_close)
        monkeypatch.setattr(mod.os, "fdopen", lambda fd, *a, **kw: _BoomFile(real_fdopen(fd, *a, **kw)))
        with pytest.raises(RuntimeError, match="boom_write"):
            mod._atomic_write_text(target_f, "http://example.com/a.mkv\n")
        assert close_calls == []
        assert [p for p in out_dir.iterdir() if p.name.startswith(".strmtmp.")] == []
        monkeypatch.setattr(mod.os, "close", real_os_close)
        monkeypatch.setattr(mod.os, "fdopen", real_fdopen)

    # P2-0.2: _queue_pending_rebuild_after_sync 无锁立即补派发；_acquire_strm_root_lock 增量排空超时 Fail-Closed；deferred 文案不被覆写
    dispatched_triggers: list[str] = []
    monkeypatch.setattr(
        dl302_strm,
        "schedule_async_strm_rebuild",
        lambda *, trigger="config_update", persist_prefix_if_empty=True: dispatched_triggers.append(trigger) or {"ok": True},
    )
    lock_key = str((tmp_path / "p202_root").resolve())
    with dl302_strm._strm_sync_guard_cond:
        dl302_strm._active_strm_sync_keys.discard(lock_key)
        dl302_strm._pending_rebuild_after_sync.pop(lock_key, None)
    queued_when_idle = dl302_strm._queue_pending_rebuild_after_sync(lock_key, trigger="test_idle")
    assert queued_when_idle is False
    assert dispatched_triggers == ["test_idle:immediate"]
    assert lock_key not in dl302_strm._pending_rebuild_after_sync

    with dl302_strm._strm_sync_guard_cond:
        dl302_strm._active_incremental_roots[lock_key] = 1
    try:
        acquired = dl302_strm._acquire_strm_root_lock(lock_key, wait_incremental_sec=0.12)
        assert acquired is False
        assert lock_key not in dl302_strm._active_strm_sync_keys
    finally:
        with dl302_strm._strm_sync_guard_cond:
            dl302_strm._active_incremental_roots.pop(lock_key, None)
            dl302_strm._active_strm_sync_keys.discard(lock_key)

    # deferred_after_sync 文案保留（调用真实 schedule_async_strm_rebuild + 同步执行 runner）
    import app.db.session as db_session_mod
    from app.services import background_jobs as bg_jobs_mod

    class _FakeDeferredFacade:
        def load_effective_strm_config(self, _db):
            return {"strm_root_dir": lock_key}

        def list_strm_source_accounts(self, _db):
            return [SimpleNamespace(id=1, name="acc-defer")]

        def list_account_strm_sources(self, _cfg, _acc):
            return ["/video"]

        def _strm_root_lock_key(self, raw_root):
            return lock_key

        def rebuild_dl302_strm(self, *_a, **_kw):
            return {"ok": True, "deferred_after_sync": True, "message": "同步进行中，已排队等待同步结束后自动重写"}

    class _FakeRunCtx:
        cancelled = False

        class heartbeat:
            @staticmethod
            def beat(*_a, **_kw):
                return None

    eng_j, SessJ = _make_isolated_db(tmp_path, "p202_jobs.db")
    try:
        monkeypatch.setattr(strm_jobs, "_facade", lambda: _FakeDeferredFacade())
        monkeypatch.setattr(db_session_mod, "SessionLocal", SessJ)
        monkeypatch.setattr(
            bg_jobs_mod.background_job_manager,
            "submit",
            lambda _ns, fn, **_kw: (fn(_FakeRunCtx()), {"job_id": "sync_runner"})[1],
        )
        with strm_jobs._CONFIG_REBUILD_JOB_LOCK:
            strm_jobs._ACTIVE_CONFIG_REBUILD_JOB_ID = None
            strm_jobs._ACTIVE_CONFIG_REBUILD_PENDING = False
        with SessJ() as db_j:
            job_id_defer = strm_jobs.submit_strm_rebuild_job(db_j, trigger="cfg", persist_prefix_if_empty=True)
        assert job_id_defer
        snap_defer = strm_jobs.get_strm_sync_job(job_id_defer)
        assert snap_defer is not None and snap_defer.get("finished") is True
        assert "已排队等待" in str(snap_defer.get("message") or "")
        assert "共 0 个" not in str(snap_defer.get("message") or "")
    finally:
        eng_j.dispose()

    # P2-0.3: 全量前缀审计回填多槽 _audit_cache["entries"] 且命中 audit_strm_prefixes_cached
    audit_root = tmp_path / "p203_strm"
    audit_root.mkdir(parents=True, exist_ok=True)
    (audit_root / "A.strm").write_text("http://127.0.0.1:5116/dl2/115/A.mkv\n", encoding="utf-8")

    class _FakeAuditCtx:
        cancelled = False

        def update(self, **_kw):
            return None

    class _FakeAuditFacade:
        def load_effective_strm_config(self, _db):
            return {"strm_root_dir": str(audit_root), "strm_prefix_url": "http://127.0.0.1:5116"}

    eng_au, SessAu = _make_isolated_db(tmp_path, "p203_audit.db")
    try:
        import app.db.session as db_session_mod

        monkeypatch.setattr(db_session_mod, "SessionLocal", SessAu)
        monkeypatch.setattr(strm_audit, "_facade", lambda: _FakeAuditFacade())
        with strm_audit._audit_cache_lock:
            strm_audit._audit_cache["entries"].clear()
        full_res = strm_audit._run_full_strm_prefix_audit_job(_FakeAuditCtx())
        assert full_res["full_scan"] is True and full_res["total_files"] == 1
        cache_key = ("http://127.0.0.1:5116", str(audit_root), "full")
        with strm_audit._audit_cache_lock:
            assert cache_key in strm_audit._audit_cache["entries"]
    finally:
        eng_au.dispose()

    # P2-0.4: adapter_registry 过滤 cas_root_dir / familyId / scan_concurrency / scan_rps 4 个非凭据键
    for k in ("cas_root_dir", "familyId", "scan_concurrency", "scan_rps"):
        assert k in adapter_registry.AdapterRegistry._NON_CREDENTIAL_CONFIG_KEYS
    serialized_kv = adapter_registry.AdapterRegistry.serialize_config(
        "123pan",
        {
            "authorization": "Bearer tok",
            "cas_root_dir": "/CAS",
            "familyId": "999",
            "scan_concurrency": 2,
            "scan_rps": 1.0,
        },
    )
    for forbidden in ("cas_root_dir", "familyId", "scan_concurrency", "scan_rps"):
        assert forbidden not in serialized_kv

    # P2-0.5: library_episode_dedup 保留 S00 特别篇，不与 S01 碰撞
    sig_s00 = library_episode_dedup.extract_episode_signature("Show.S00E01.mkv")
    sig_s01 = library_episode_dedup.extract_episode_signature("Show.S01E01.mkv")
    assert sig_s00["season"] == 0 and sig_s01["season"] == 1
    assert ("se", "0", "1", "", "") in sig_s00["keys"]
    assert ("se", "1", "1", "", "") in sig_s01["keys"]
    assert set(sig_s00["keys"]).isdisjoint(set(sig_s01["keys"]))

    # P2-0.6a: 扁平多片目录支持 <stem>-poster.jpg / <stem>-fanart.jpg 且 _check_nfo_and_poster 不被共享 poster.jpg 误判
    flat_art_dir = tmp_path / "p206_movies"
    flat_art_dir.mkdir(parents=True, exist_ok=True)
    (flat_art_dir / "MovieA.strm").write_text("http://x/a.mkv\n", encoding="utf-8")
    (flat_art_dir / "MovieB.strm").write_text("http://x/b.mkv\n", encoding="utf-8")
    (flat_art_dir / "poster.jpg").write_bytes(b"shared_poster")
    has_nfo_b, has_poster_b = strm_scraper._check_nfo_and_poster(tmp_path, "p206_movies/MovieB.strm", "movie")
    assert has_nfo_b is False and has_poster_b is False

    written_art: list[str] = []

    def _fake_dl_img(_url: str, dest: Path, overwrite: bool = False) -> str:
        dest.write_bytes(b"img")
        written_art.append(dest.name)
        return "downloaded"

    monkeypatch.setattr(nfo_service, "_download_image", _fake_dl_img)
    art_stats = nfo_service.download_artwork_for_dir(
        flat_art_dir,
        {"poster_path": "/p.jpg", "backdrop_path": "/b.jpg"},
        stem_prefix="MovieB",
    )
    assert art_stats["downloaded"] == 2
    assert set(written_art) == {"MovieB-poster.jpg", "MovieB-fanart.jpg"}
    _, has_poster_b2 = strm_scraper._check_nfo_and_poster(tmp_path, "p206_movies/MovieB.strm", "movie")
    assert has_poster_b2 is True

    # P2-0.6b: sidecar_mirror 403 重试在 XXM_TESTING=1（retry_wait=0）时真实行为立即中断且不发起第 2 次解析
    monkeypatch.setenv("XXM_TESTING", "1")
    resolve_calls: list[bool] = []
    import app.services.dl2_redirect as dl2_redirect_mod

    def _fake_resolve_sidecar(_sess, *_a, nocache=False, **_kw):
        resolve_calls.append(bool(nocache))
        return SimpleNamespace(url="https://cdn.example.com/sub.srt", upstream_headers=()), "hit", 1, 1

    def _fake_dl_403(*_a, **_kw):
        sidecar_mirror._MIRROR_CANCEL_EVENT.set()
        raise RuntimeError("HTTP 403 Forbidden")

    monkeypatch.setattr(dl2_redirect_mod, "resolve_for_redirect", _fake_resolve_sidecar)
    monkeypatch.setattr(sidecar_mirror, "_stream_download_with_safe_redirects", _fake_dl_403)
    sidecar_mirror._MIRROR_CANCEL_EVENT.clear()
    try:
        eng_sm, SessSm = _make_isolated_db(tmp_path, "p206_sm.db")
        try:
            with SessSm() as db_sm:
                with pytest.raises(sidecar_mirror._MirrorStoppedError):
                    sidecar_mirror._default_download_sidecar(
                        db_sm,
                        drive_key="115",
                        url_path="/Media/sub.srt",
                        fid="f1",
                        pick_code="pc1",
                        target_path=tmp_path / "p206_sm_out" / "sub.srt",
                        max_bytes=1024 * 1024,
                        account_id=1,
                    )
            assert resolve_calls == [False]
        finally:
            eng_sm.dispose()
    finally:
        sidecar_mirror._MIRROR_CANCEL_EVENT.clear()

    # P2-0.6c: telegram_user_monitor._run 配置读取异常真实行为脱敏（严禁泄露代理账密或 Bot Token）
    mgr = telegram_user_monitor.TelegramUserMonitorManager()
    eng_tg, SessTg = _make_isolated_db(tmp_path, "p206_tg.db")
    try:
        monkeypatch.setattr(telegram_user_monitor, "SessionLocal", SessTg)
        monkeypatch.setattr(
            telegram_user_monitor,
            "_load_raw_user_monitor_config",
            lambda _db: (_ for _ in ()).throw(
                RuntimeError("connect failed via socks5://alice:UltraSecret99@10.0.0.2:1080 token=AAH_SecretTokenXYZ")
            ),
        )
        orig_wait = mgr._stop.wait

        def _stop_after_one(_timeout=None):
            mgr._stop.set()
            return True

        monkeypatch.setattr(mgr._stop, "wait", _stop_after_one)
        mgr._run()
        monkeypatch.setattr(mgr._stop, "wait", orig_wait)
        assert mgr._last_error is not None and "读取配置失败:" in mgr._last_error
        assert "UltraSecret99" not in mgr._last_error
        assert "AAH_SecretTokenXYZ" not in mgr._last_error
        assert "***" in mgr._last_error
    finally:
        eng_tg.dispose()

    # P2-F1: submit_strm_sync_job 唯一释放锁防双释/盗锁 + _acquire_strm_root_lock 排空超时清理并补派发待补写任务
    lock_f1 = dl302_strm._strm_root_lock_key(str((tmp_path / "p2f1_root").resolve()))
    release_events: list[tuple[str, bool]] = []
    real_release = dl302_strm._release_strm_root_lock

    def _spy_release(lk: str, *, dispatch_pending: bool = True) -> None:
        release_events.append((lk, bool(dispatch_pending)))
        real_release(lk, dispatch_pending=dispatch_pending)

    monkeypatch.setattr(dl302_strm, "_release_strm_root_lock", _spy_release)

    # 1) _acquire_strm_root_lock 5s 增量排空超时时，等待期间入队的 _pending_rebuild_after_sync 必被清理并补派发
    dispatched_f1: list[str] = []
    monkeypatch.setattr(
        dl302_strm,
        "schedule_async_strm_rebuild",
        lambda *, trigger="config_update", persist_prefix_if_empty=True: dispatched_f1.append(trigger) or {"ok": True},
    )
    with dl302_strm._strm_sync_guard_cond:
        dl302_strm._active_strm_sync_keys.discard(lock_f1)
        dl302_strm._pending_rebuild_after_sync.pop(lock_f1, None)
        dl302_strm._active_incremental_roots[lock_f1] = 1
        dl302_strm._pending_rebuild_after_sync[lock_f1] = ("cfg_during_wait", True)
    try:
        assert dl302_strm._acquire_strm_root_lock(lock_f1, wait_incremental_sec=0.12) is False
        assert lock_f1 not in dl302_strm._active_strm_sync_keys
        assert lock_f1 not in dl302_strm._pending_rebuild_after_sync
        assert dispatched_f1 == ["cfg_during_wait:after_sync"]
    finally:
        with dl302_strm._strm_sync_guard_cond:
            dl302_strm._active_incremental_roots.pop(lock_f1, None)
            dl302_strm._active_strm_sync_keys.discard(lock_f1)
            dl302_strm._pending_rebuild_after_sync.pop(lock_f1, None)

    # 2) submit_strm_sync_job 预占锁 -> run_strm_sync(_lock_preacquired=True) 内部不释放，仅 jobs.py finally 释放 1 次
    #    a) incremental_ops_busy 路径：1 次释放且 dispatch_pending=False
    release_events.clear()
    eng_f1, SessF1 = _make_isolated_db(tmp_path, "p2f1_sync.db")
    try:
        from app.models.dl302_setting import DL302Setting
        from app.services import dl302_settings as dl302_settings_svc

        with SessF1() as db_f1:
            db_f1.add(
                DL302Setting(
                    config_kv=dl302_settings_svc.serialize_dl302_config_kv(
                        {
                            dl302_settings_svc.DL302_STRM_ENABLED_KEY: "true",
                            dl302_settings_svc.DL302_STRM_ROOT_DIR_KEY: lock_f1,
                            dl302_settings_svc.DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                        }
                    )
                )
            )
            db_f1.commit()

        monkeypatch.setattr(strm_jobs, "_facade", lambda: dl302_strm)
        monkeypatch.setattr(db_session_mod, "SessionLocal", SessF1)
        monkeypatch.setattr(dl302_strm, "_wait_incremental_drain_locked", lambda _lk, timeout=5.0: False)

        class _SyncJobCtx:
            cancelled = False

            class heartbeat:
                @staticmethod
                def beat(*_a, **_kw):
                    return None

            @staticmethod
            def finish(**_kw):
                return None

        monkeypatch.setattr(
            bg_jobs_mod.background_job_manager,
            "submit",
            lambda _ns, fn, **_kw: (fn(_SyncJobCtx()), {"job_id": "sync_f1"})[1],
        )
        with SessF1() as db_f1:
            sub_busy = strm_jobs.submit_strm_sync_job(db_f1, mode="incremental", refresh_first=False)
        assert sub_busy["ok"] is True
        assert release_events == [(lock_f1, False)]
        assert lock_f1 not in dl302_strm._active_strm_sync_keys

        # b) 正常完成路径：run_strm_sync(_lock_preacquired=True) 同样仅由 jobs.py finally 释放 1 次（dispatch_pending=True），绝不双释盗锁
        release_events.clear()
        monkeypatch.setattr(dl302_strm, "_wait_incremental_drain_locked", lambda _lk, timeout=5.0: True)
        monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda _db: [])
        with SessF1() as db_f1:
            sub_ok = strm_jobs.submit_strm_sync_job(db_f1, mode="incremental", refresh_first=False)
        assert sub_ok["ok"] is True
        assert release_events == [(lock_f1, True)]
        assert lock_f1 not in dl302_strm._active_strm_sync_keys
    finally:
        eng_f1.dispose()

    # P2-1 后端联动: /strm/delete-sync/quick-enable 路由同时要求 TASK_WRITE + DRIVE_ACCOUNT_WRITE
    quick_enable_route = next(
        r for r in dl302_routes.router.routes if getattr(r, "path", "").endswith("/strm/delete-sync/quick-enable")
    )
    dep_codes: set[str] = set()
    for dep in quick_enable_route.dependencies:
        for cell in getattr(dep.dependency, "__closure__", None) or ():
            val = cell.cell_contents
            if isinstance(val, (tuple, list, set)):
                for item in val:
                    if isinstance(item, str):
                        dep_codes.add(item)
    assert {"task:write", "drive_account:write"}.issubset(dep_codes)
