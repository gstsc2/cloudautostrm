"""v2.60.0 Stage 2-R1 回归测试：:8097 反代安全/协议修复（B-1/B-2/M-1/M-2/M-3/M-4/M-6）、三波次开机编排与 4 大守护防锁退。"""

from __future__ import annotations

from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.core.errors import ApiError
from app.services import dl2_redirect, dl2_reverse_proxy, dl302_settings, playback_sync
from app.services.background_jobs import BackgroundJobManager
from app.services.dl2_redirect_parts.primitives import DirectLink
from app.services.startup_sequencer import StartupSequencer, StartupStep


def _start_http_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    host, port = srv.server_address
    return srv, f"http://{host}:{port}"


def test_b1_pb_source_cache_token_isolation_overwrite_and_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    """[B-1] _pb_source_cache 按 token 隔离防跨用户越权，新 PlaybackInfo 覆写首源，apply_local_playback_invalidation 清空热缓存。"""
    emby_items_calls: list[tuple[str, str]] = []
    current_path = {"val": "http://192.168.9.10:5116/dl2/115/剧/ep1.mkv?token=secret_tok_1"}
    resolved_paths: list[str] = []

    class _MockEmby(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            if "/PlaybackInfo" in self.path:
                body = json.dumps(
                    {
                        "PlaySessionId": "ps-1",
                        "MediaSources": [
                            {
                                "Id": "ms-primary",
                                "Path": current_path["val"],
                                "Container": "mkv",
                                "SupportsDirectPlay": True,
                                "SupportsDirectStream": True,
                            },
                            {
                                "Id": "ms-alt",
                                "Path": "http://192.168.9.10:5116/dl2/115/剧/ep1_alt.mkv?token=secret_tok_1",
                                "Container": "mkv",
                                "SupportsDirectPlay": True,
                                "SupportsDirectStream": True,
                            },
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            tok = self.headers.get("X-Emby-Token") or ""
            if "/Items" in self.path:
                emby_items_calls.append((self.path, tok))
                if tok != "tok_user_A":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps({"Items": [{"Id": "1001", "Path": current_path["val"]}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            # 未被劫持时透传到 Emby 流接口返回 403
            self.send_response(403)
            self.end_headers()

    srv, base_url = _start_http_server(_MockEmby)
    try:
        def _fake_resolve(_engine, drive_key, rel_path, **_kw):
            resolved_paths.append(rel_path)
            return (
                DirectLink(
                    account_id=1,
                    account_name="acc1",
                    url=f"https://cdn.example.com/{rel_path}",
                    fid="f1",
                    size=1024,
                    mode="redirect",
                ),
                "miss",
                1.0,
                1.0,
            )

        monkeypatch.setattr(dl2_redirect, "resolve_for_redirect_in_fresh_session", _fake_resolve)
        monkeypatch.setattr(dl2_redirect, "schedule_next_episode_prewarm", lambda **_kw: None)
        monkeypatch.setattr(dl2_redirect, "get_dl2_playback_options", lambda _db: {"quark_intranet_transport": "auto"})

        asgi_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {"id": "t1", "type": "emby", "target_url": base_url, "listen_addr": ":18097", "rewrite_playback_info": True},
            networks=[],
        )

        async def _run() -> None:
            transport = httpx.ASGITransport(app=asgi_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1) User A 调用 PlaybackInfo 写入热缓存
                r_pb1 = await client.post("/emby/Items/1001/PlaybackInfo?api_key=tok_user_A", json={})
                assert r_pb1.status_code == 200

                # 2) User B 伪造/持不同 token 访问流接口，严禁命中 User A 的热缓存
                r_b = await client.get("/emby/Videos/1001/stream.mkv?API_KEY=tok_user_B", follow_redirects=False)
                assert r_b.status_code == 403  # 未劫持，透传给上游拒绝
                assert any(tok == "tok_user_B" for _, tok in emby_items_calls)

                # 3) User A 命中 0-RTT 热缓存（不再调 /emby/Items）
                items_before = len(emby_items_calls)
                r_a1 = await client.get("/emby/Videos/1001/stream.mkv?api_key=tok_user_A", follow_redirects=False)
                assert r_a1.status_code == 302
                assert len(emby_items_calls) == items_before
                assert resolved_paths[-1] == "剧/ep1.mkv"

                # 4) 换源：新 PlaybackInfo 必须覆写首源 (tok_sig, item_id, "")
                current_path["val"] = "http://192.168.9.10:5116/dl2/115/剧/ep2.mkv?token=secret_tok_2"
                r_pb2 = await client.post("/emby/Items/1001/PlaybackInfo?api_key=tok_user_A", json={})
                assert r_pb2.status_code == 200
                r_a2 = await client.get("/emby/Videos/1001/stream.mkv?api_key=tok_user_A", follow_redirects=False)
                assert r_a2.status_code == 302
                assert resolved_paths[-1] == "剧/ep2.mkv"

                # 5) apply_local_playback_invalidation 清空热缓存 -> 下次必须回源 /emby/Items
                playback_sync.apply_local_playback_invalidation(clear_dl2_cache=True)
                items_before_inv = len(emby_items_calls)
                r_a3 = await client.get("/emby/Videos/1001/stream.mkv?api_key=tok_user_A", follow_redirects=False)
                assert r_a3.status_code == 302
                assert len(emby_items_calls) > items_before_inv

        import asyncio

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_b2_single_hop_proxy_forwards_client_ua_and_evicts_adapter_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """[B-2] single-hop-proxy（browser-cors）自动透传客户端 UA 到上游及刷新回调，403 驱逐同步清 AdapterFactory。"""
    captured_upstream_hdrs: list[tuple[tuple[str, str], ...]] = []
    captured_refresh_hdrs: list[tuple[tuple[str, str], ...]] = []
    evict_calls: list[tuple[str | None, str | None]] = []

    class _MockEmby(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(
                {"Items": [{"Id": "2001", "Path": "http://192.168.9.10:5116/dl2/115/剧/ep1.mkv?token=t1"}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, base_url = _start_http_server(_MockEmby)
    try:
        def _fake_resolve(_engine, drive_key, rel_path, **_kw):
            return (
                DirectLink(
                    account_id=9,
                    account_name="acc115",
                    url="https://cdn115.example.com/file.mkv",
                    fid="fid9",
                    size=4096,
                    mode="redirect",
                    upstream_headers=(),  # 模拟 115 默认空 upstream_headers
                ),
                "miss",
                1.0,
                1.0,
            )

        async def _fake_proxy_stream(request, **kwargs):
            captured_upstream_hdrs.append(kwargs["upstream_headers"])
            # 模拟 403 触发 on_auth_error 和 refresh_upstream
            kwargs["on_auth_error"]()
            _u, refreshed_hdrs = kwargs["refresh_upstream"]()
            captured_refresh_hdrs.append(refreshed_hdrs)
            from starlette.responses import Response

            return Response(status_code=206, content=b"ok", headers=kwargs.get("extra_headers") or {})

        from app.extensions.adapters.adapter_factory import AdapterFactory

        monkeypatch.setattr(dl2_redirect, "resolve_for_redirect_in_fresh_session", _fake_resolve)
        monkeypatch.setattr(dl2_redirect, "schedule_next_episode_prewarm", lambda **_kw: None)
        monkeypatch.setattr(dl2_redirect, "get_dl2_playback_options", lambda _db: {"quark_intranet_transport": "auto"})
        monkeypatch.setattr("app.services.dl2_stream_proxy.proxy_stream_response", _fake_proxy_stream)
        monkeypatch.setattr(
            AdapterFactory,
            "clear_cache",
            classmethod(lambda cls, drive_type=None, account_name=None: evict_calls.append((drive_type, account_name))),
        )

        asgi_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {"id": "t2", "type": "emby", "target_url": base_url, "listen_addr": ":18098"},
            networks=[],
        )

        async def _run() -> None:
            transport = httpx.ASGITransport(app=asgi_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                ua_str = "Mozilla/5.0 (Windows NT 10.0) Chrome/131.0.0.0 Safari/537.36"
                r = await client.get(
                    "/emby/Videos/2001/stream.mkv?api_key=tok_browser",
                    headers={"User-Agent": ua_str, "Origin": "https://emby.example.com"},
                )
                assert r.status_code == 206
                assert r.headers.get("X-CloudAutoStrm-Proxy") == "single-hop-proxy:browser-cors"
                assert ("User-Agent", ua_str) in captured_upstream_hdrs[0]
                assert ("User-Agent", ua_str) in captured_refresh_hdrs[0]
                assert ("115", "acc115") in evict_calls

        import asyncio

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_m1_m3_m4_m6_playbackinfo_sanitize_remux_options_cors_and_browse_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[M-1/M-3/M-4/M-6] 纯转码脱敏写回、HLS Remux 保留、相对 URL 规范化、OPTIONS 放行、HEAD CORS、详情页跳过预热。"""
    # M-4: _complete_direct_stream_url 保证前导 / 且覆写空值参数不重复追加
    completed = dl2_reverse_proxy._complete_direct_stream_url(
        "Videos/77/stream?Static=&MediaSourceId=&api_key=",
        path_prefix="/emby",
        item_id="77",
        ms_id="ms-77",
        ext=".mkv",
        play_session_id="ps-77",
        token="tok-77",
    )
    assert completed.startswith("/Videos/77/stream.mkv?")
    assert completed.count("MediaSourceId=") == 1
    assert completed.count("Static=") == 1
    assert completed.count("api_key=") == 1
    assert "MediaSourceId=ms-77" in completed
    assert "api_key=tok-77" in completed

    # M-4 + M-1: HLS Remux（SupportsDirectPlay=False, SupportsDirectStream=True, TranscodingUrl 非空, DirectStreamUrl 空）不强改但脱敏 Path
    pb_remux = {
        "PlaySessionId": "ps-remux",
        "MediaSources": [
            {
                "Id": "ms-remux",
                "Path": "http://10.0.0.8:5116/dl2/115/电影/test.mkv?token=TOPSECRET",
                "SupportsDirectPlay": False,
                "SupportsDirectStream": True,
                "DirectStreamUrl": "",
                "TranscodingUrl": "/emby/videos/88/master.m3u8?api_key=tok",
            }
        ],
    }
    stats: dict[str, int] = {}
    out_pb, rw_cnt = dl2_reverse_proxy.rewrite_emby_playback_info_payload(
        pb_remux,
        item_id="88",
        request_path="/emby/Items/88/PlaybackInfo",
        token="tok",
        stats=stats,
    )
    assert rw_cnt == 0
    assert stats["path_sanitized"] == 1
    assert "TOPSECRET" not in out_pb["MediaSources"][0]["Path"]
    assert "10.0.0.8" not in out_pb["MediaSources"][0]["Path"]
    assert out_pb["MediaSources"][0]["DirectStreamUrl"] == ""

    # 端到端 ASGI 验证 M-1 响应体脱敏、M-3 OPTIONS 放行 + HEAD CORS、M-6 IsPlayback=false 跳过预热
    prewarm_called: list[str] = []
    options_seen = {"flag": False}

    class _MockEmby(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_OPTIONS(self) -> None:  # noqa: N802
            options_seen["flag"] = True
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if "/Items" in self.path:
                body = json.dumps(
                    {"Items": [{"Id": "3001", "Path": "http://10.0.0.8:5116/dl2/115/剧/a.mkv?token=SECRET_TK"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            if "/Items/3001/PlaybackInfo" in self.path:
                # 纯转码响应（SupportsDirectPlay=False, SupportsDirectStream=False, TranscodingUrl 非空）
                body = json.dumps(
                    {
                        "MediaSources": [
                            {
                                "Id": "ms-tx",
                                "Path": "http://10.0.0.8:5116/dl2/115/剧/a.mkv?token=SECRET_TK",
                                "SupportsDirectPlay": False,
                                "SupportsDirectStream": False,
                                "TranscodingUrl": "/emby/videos/3001/master.m3u8",
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv, base_url = _start_http_server(_MockEmby)
    try:
        monkeypatch.setenv("REVERSE_PROXY_TEST_PREWARM", "1")
        monkeypatch.setattr(dl2_redirect, "is_dl2_enabled", lambda: True)
        monkeypatch.setattr(dl2_redirect, "is_dl2_prewarm_enabled", lambda: True)
        monkeypatch.setattr(
            dl2_redirect,
            "resolve_for_redirect_in_fresh_session",
            lambda _eng, dk, rp, **kw: (
                prewarm_called.append(rp) if kw.get("from_prewarm") else None,
                (
                    DirectLink(
                        account_id=1,
                        account_name="a1",
                        url="https://cdn.example.com/a.mkv",
                        fid="f1",
                        size=2048,
                        mode="redirect",
                    ),
                    "miss",
                    1.0,
                    1.0,
                ),
            )[1],
        )
        monkeypatch.setattr(dl2_redirect, "probe_redirect_head_meta", lambda *_a, **_kw: (2048, "video/x-matroska"))
        monkeypatch.setattr(dl2_redirect, "get_dl2_playback_options", lambda _db: {"quark_intranet_transport": "auto"})

        asgi_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {"id": "t3", "type": "emby", "target_url": base_url, "listen_addr": ":18099"},
            networks=[],
        )

        async def _run() -> None:
            transport = httpx.ASGITransport(app=asgi_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # M-1: 纯转码响应必须写回脱敏 JSON（零内网 IP / SECRET_TK 泄露）
                # M-6: 显式 IsPlayback=false 跳过抢跑预热
                r_pb = await client.post(
                    "/emby/Items/3001/PlaybackInfo?api_key=tok_c&IsPlayback=false",
                    json={"AutoOpenLiveStream": False},
                    headers={"User-Agent": "Infuse/7.8"},
                )
                assert r_pb.status_code == 200
                assert r_pb.headers.get("X-CloudAutoStrm-Proxy") == "playbackinfo-sanitize:1"
                assert "SECRET_TK" not in r_pb.text
                assert "10.0.0.8" not in r_pb.text
                assert prewarm_called == []

                # M-3: OPTIONS 预检透传给 Emby，不进 302 劫持
                r_opt = await client.options("/emby/Videos/3001/stream.mkv?api_key=tok_c")
                assert r_opt.status_code == 204
                assert options_seen["flag"] is True

                # M-3: HEAD 带 Origin 补齐 CORS 头
                r_head = await client.head(
                    "/emby/Videos/3001/stream.mkv?api_key=tok_c",
                    headers={"Origin": "https://web.example.com"},
                )
                assert r_head.status_code == 200
                assert r_head.headers.get("Access-Control-Allow-Origin") == "https://web.example.com"
                assert r_head.headers.get("Vary") == "Origin"
                assert "Content-Length" in str(r_head.headers.get("Access-Control-Expose-Headers") or "")

        import asyncio

        asyncio.run(_run())
        assert isinstance(dl2_reverse_proxy._PB_PREWARM_RECENT, OrderedDict)
    finally:
        srv.shutdown()
        srv.server_close()


def test_m2_readonly_reload_watcher_auto_heal_and_target_validation(
    monkeypatch: pytest.MonkeyPatch,
    db_session,
) -> None:
    """[M-2] reload_reverse_proxy 纯只读不写空表、validate_proxy_targets 拒启用空 target_url、PlaybackStateWatcher 自愈 _LAST_ERROR。"""
    from app.models.dl302_setting import DL302Setting

    # 1) validate_proxy_targets 拒绝 enabled=True 且 target_url=""
    with pytest.raises(ApiError) as exc_info:
        dl302_settings.validate_proxy_targets(
            [{"name": "Emby", "type": "emby", "target_url": "", "listen_addr": ":8097", "enabled": True}]
        )
    assert exc_info.value.code == "DL302_PROXY_TARGET_URL_INVALID"
    # disabled 时允许 target_url=""
    disabled_json = dl302_settings.validate_proxy_targets(
        [{"name": "Emby", "type": "emby", "target_url": "", "listen_addr": ":8097", "enabled": False}]
    )
    assert disabled_json is not None

    # 2) reload_reverse_proxy() 对空 dl302_settings 表纯只读（不插入任何行）
    db_session.query(DL302Setting).delete()
    db_session.commit()
    st = dl2_reverse_proxy.reload_reverse_proxy()
    assert st["running"] is False
    assert db_session.query(DL302Setting).count() == 0

    # 3) PlaybackStateWatcher 检测到冷启读库暂态错误时自动重拉自愈
    reloaded = {"cnt": 0}
    monkeypatch.setattr(dl2_reverse_proxy, "is_reverse_proxy_enabled", lambda: True)
    monkeypatch.setattr(dl2_reverse_proxy, "is_reverse_proxy_transient_error", lambda: reloaded["cnt"] == 0)
    monkeypatch.setattr(
        dl2_reverse_proxy,
        "reload_reverse_proxy",
        lambda: reloaded.__setitem__("cnt", reloaded["cnt"] + 1) or {"running": True},
    )
    watcher = playback_sync.PlaybackStateWatcher(interval_sec=5.0)
    monkeypatch.setattr(watcher, "_read_db_stamps", lambda: ("sig0", {}))
    assert watcher.poll_once() == {"dl_changed": False, "acc_changed": False}
    assert reloaded["cnt"] == 1


def test_m2_single_process_patch_config_reloads_reverse_proxy_once(
    monkeypatch: pytest.MonkeyPatch,
    db_session,
) -> None:
    """[M-2] 单进程模式 PATCH /api/dl302/config 仅触发 1 次 reload_reverse_proxy，避免重复停启 :8097。"""
    from fastapi.testclient import TestClient
    from app.core.permissions import TASK_READ, TASK_WRITE
    from app.core.security import create_access_token
    from app.db.session import get_db
    from app.main import app
    from app.models.permission import Permission
    from app.models.role import Role
    from app.models.user import User

    role = Role(name="r_m2_dl302", description="m2")
    db_session.add(role)
    db_session.flush()
    for code in (TASK_READ, TASK_WRITE):
        perm = db_session.query(Permission).filter(Permission.code == code).first()
        if perm is None:
            perm = Permission(code=code, name=code)
            db_session.add(perm)
            db_session.flush()
        role.permissions.append(perm)
    user = User(username="m2_admin", email="m2_admin@local.test", hashed_password="x", is_active=True)
    user.roles.append(role)
    db_session.add(user)
    db_session.commit()
    token = create_access_token(subject=str(user.id), permissions=[TASK_READ, TASK_WRITE])

    reload_calls = {"cnt": 0}
    monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: False)
    monkeypatch.setattr(dl2_reverse_proxy, "is_reverse_proxy_enabled", lambda: True)
    monkeypatch.setattr(
        dl2_reverse_proxy,
        "reload_reverse_proxy",
        lambda: reload_calls.__setitem__("cnt", reload_calls["cnt"] + 1) or {"running": False, "note": "ok"},
    )

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        tc = TestClient(app)
        reload_calls["cnt"] = 0
        resp = tc.patch(
            "/api/dl302/config",
            json={"auto_balance": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert reload_calls["cnt"] == 1
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_p2_0_startup_sequencer_waves_isolation_and_zero_ms_cancel() -> None:
    """[P2-0] 三波次开机编排：按波次顺序执行、单步异常不阻断后续、停机 0ms 取消未到时波次。"""
    mgr = BackgroundJobManager(max_workers=2)
    try:
        # 1) 顺序与异常隔离
        executed: list[str] = []
        seq = StartupSequencer(job_manager=mgr)
        seq.start(
            [
                StartupStep(name="wave2_step", wave=2, delay_seconds=0.05, fn=lambda: executed.append("w2")),
                StartupStep(name="wave1_fail", wave=1, delay_seconds=0.01, fn=lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
                StartupStep(name="wave1_ok", wave=1, delay_seconds=0.02, fn=lambda: executed.append("w1")),
            ]
        )
        assert mgr.wait_idle(timeout_seconds=3.0)
        st = seq.status()
        assert executed == ["w1", "w2"]
        assert "wave1_fail" in st["failed"]
        assert st["completed"] == ["wave1_ok", "wave2_step"]

        # 2) 长延迟波次在 stop() 时 <0.3s 立即取消且不执行
        late_ran = {"flag": False}
        seq2 = StartupSequencer(job_manager=mgr)
        seq2.start(
            [
                StartupStep(name="late_wave2", wave=2, delay_seconds=30.0, fn=lambda: late_ran.__setitem__("flag", True)),
            ]
        )
        time.sleep(0.05)
        t0 = time.monotonic()
        seq2.stop(wait_seconds=1.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        assert late_ran["flag"] is False
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_p2_0_four_daemons_survive_startup_sqlite_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """[P2-0] 4 大常驻守护线程（TG Bot / TG 个人号 / 115 实时 / PlaybackStateWatcher）首轮遇 database is locked 均不退出。"""
    lock_err = OperationalError("SELECT 1", {}, Exception("database is locked"))

    # 1) TelegramUserMonitorManager
    from app.services.telegram_user_monitor import TelegramUserMonitorManager

    tg_um = TelegramUserMonitorManager()
    um_calls = {"n": 0}

    def _um_load():
        um_calls["n"] += 1
        if um_calls["n"] == 1:
            raise lock_err
        tg_um._stop.set()
        return {"enabled": False, "monitored_chats": []}

    monkeypatch.setattr(tg_um, "_load_config_with_retry", _um_load)
    monkeypatch.setattr(tg_um._reload_ev, "wait", lambda timeout=None: False)
    tg_um._run()
    assert um_calls["n"] >= 2

    # 2) Cloud115LifeRealtimeDaemon
    from app.services.lsdir_engine.life_115_daemon import Cloud115LifeRealtimeDaemon

    life_d = Cloud115LifeRealtimeDaemon()
    life_calls = {"n": 0}

    def _life_poll():
        life_calls["n"] += 1
        if life_calls["n"] == 1:
            raise lock_err
        life_d._stop_event.set()
        return {"ran": 0, "watched": 0, "next_wait": 1.0}

    monkeypatch.setattr(life_d, "poll_once", _life_poll)
    monkeypatch.setattr(life_d._stop_event, "wait", lambda timeout=None: False)
    monkeypatch.setattr(life_d._wake_event, "wait", lambda timeout=None: False)
    life_d._run_loop()
    assert life_calls["n"] >= 2

    # 3) PlaybackStateWatcher
    watcher = playback_sync.PlaybackStateWatcher(interval_sec=2.0)
    w_calls = {"n": 0}

    def _w_poll():
        w_calls["n"] += 1
        if w_calls["n"] == 1:
            raise lock_err
        watcher._stop_event.set()
        return {"dl_changed": False, "acc_changed": False}

    monkeypatch.setattr(watcher, "poll_once", _w_poll)
    monkeypatch.setattr(watcher._stop_event, "wait", lambda timeout=None: watcher._stop_event.is_set())
    watcher._run_loop()
    assert w_calls["n"] >= 2

    # 4) TelegramBotManager
    from app.extensions.runtime.telegram_bot_manager import TelegramBotManager

    tg_bot = TelegramBotManager()
    bot_calls = {"n": 0}

    def _bot_load():
        bot_calls["n"] += 1
        if bot_calls["n"] == 1:
            raise lock_err
        tg_bot._stop.set()
        return None, None, None

    monkeypatch.setattr(tg_bot, "_load_runtime", _bot_load)
    monkeypatch.setattr(tg_bot, "_record_bot_log", lambda **_kw: None)
    monkeypatch.setattr("app.extensions.runtime.telegram_bot_manager._run_db_op_with_retry", lambda *_a, **_kw: None)
    monkeypatch.setattr(tg_bot._wakeup, "wait", lambda timeout=None: False)
    tg_bot._run()
    assert bot_calls["n"] >= 2
