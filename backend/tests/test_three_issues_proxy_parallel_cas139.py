"""回归测试：覆盖 8097 反代 gzip/热重载/字段统一、夸克多路并行有界 Range 预取、移动 139 秒传协议对齐 OpenList。"""

from __future__ import annotations

import asyncio
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import socket
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.services import cas_rapid_upload, dl2_redirect, dl2_reverse_proxy, dl2_stream_proxy
from app.services.dl302_settings import parse_proxy_targets_json


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ==============================================================================
# 1. 可选反代 8097：gzip Content-Encoding 剥离 + reload 幂等 + 配置字段统一
# ==============================================================================


def test_reverse_proxy_strips_content_encoding_on_gzip_response():
    """上游返回 gzip 压缩体时，httpx 解压后反代必须剥离 content-encoding，返回明文 JSON。"""
    assert "content-encoding" in dl2_reverse_proxy._HOP_BY_HOP
    assert "content-encoding" not in dl2_reverse_proxy._REQ_HOP_BY_HOP

    payload_obj = {"Items": [{"Id": "1", "Name": "电影"}, {"Id": "2", "Name": "剧集"}]}
    raw_json = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
    gzipped_body = gzip.compress(raw_json)

    class _GzipHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(gzipped_body)))
            self.end_headers()
            self.wfile.write(gzipped_body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    up_port = _pick_free_port()
    httpd = HTTPServer(("127.0.0.1", up_port), _GzipHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        proxy_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {"target_url": f"http://127.0.0.1:{up_port}", "type": "generic"},
            networks=[],
        )

        async def _call():
            transport = httpx.ASGITransport(app=proxy_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://proxy.local") as client:
                return await client.get("/emby/Users/u1/Views", headers={"Accept-Encoding": "gzip"})

        resp = asyncio.run(_call())
        assert resp.status_code == 200
        assert "content-encoding" not in {k.lower() for k in resp.headers.keys()}
        assert resp.content.startswith(b"{")
        assert resp.json() == payload_obj
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2.0)


def test_reverse_proxy_reload_is_idempotent_three_times(monkeypatch):
    """连续调用 reload_reverse_proxy() 三次不报端口占用，端口始终只有 1 个存活 listener。"""
    up_port = _pick_free_port()
    listen_port = _pick_free_port()

    fake_cfg = {
        "proxy_targets": [
            {
                "id": "t1",
                "name": "emby",
                "type": "emby",
                "target_url": f"http://192.168.1.50:{up_port}",
                "listen_addr": f"127.0.0.1:{listen_port}",
                "enabled": True,
            }
        ],
        "intranet_cidrs": ["127.0.0.0/8"],
    }

    monkeypatch.setenv("REVERSE_PROXY_302_ENABLED", "1")
    monkeypatch.setattr("app.services.dl302_settings.get_or_create_dl302_setting", lambda db: object())
    monkeypatch.setattr("app.services.dl302_settings.load_dl302_config", lambda item: fake_cfg)

    try:
        for i in range(3):
            st = dl2_reverse_proxy.reload_reverse_proxy()
            assert st["enabled"] is True, f"round {i}: {st}"
            assert st["running"] is True, f"round {i}: {st}"
            assert st["last_error"] is None, f"round {i}: {st}"
            assert len(st["listeners"]) == 1, f"round {i}: {st}"
            assert st["listeners"][0]["port"] == listen_port
            assert st["listeners"][0]["listening"] is True
    finally:
        monkeypatch.setenv("REVERSE_PROXY_302_ENABLED", "0")
        st_off = dl2_reverse_proxy.reload_reverse_proxy()
        assert st_off["running"] is False
        assert st_off["listeners"] == []


def test_reverse_proxy_target_schema_normalization():
    """统一规整 target_url + listen_addr，同时兼容旧 url / listen_port。"""
    norm = dl2_reverse_proxy.normalize_proxy_target(
        {"name": "emby", "type": "emby", "url": "http://127.0.0.1:8096", "listen_port": 8097}
    )
    assert norm["target_url"] == "http://127.0.0.1:8096"
    assert norm["listen_addr"] == ":8097"
    assert "url" not in norm
    assert "listen_port" not in norm

    parsed = parse_proxy_targets_json(
        json.dumps([{"id": "a1", "name": "emby", "type": "emby", "url": "http://10.0.0.2:8096", "listen_port": 8097}])
    )
    assert len(parsed) == 1
    assert parsed[0]["target_url"] == "http://10.0.0.2:8096"
    assert parsed[0]["listen_addr"] == ":8097"


# ==============================================================================
# 2. 夸克单流多路并行有界 Range 预取
# ==============================================================================


class _FakeRangeResponse:
    def __init__(
        self,
        *,
        status_code: int,
        headers: dict[str, str],
        data: bytes,
        delay: float = 0.0,
        chunk_delay: float = 0.0,
        tracker: dict[str, Any],
    ) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers(headers)
        self._data = data
        self._delay = delay
        self._chunk_delay = chunk_delay
        self._tracker = tracker
        self.closed = False
        tracker["opened"] += 1

    async def aiter_bytes(self, chunk_size: int = 65536):
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        for off in range(0, len(self._data), chunk_size):
            if self._chunk_delay > 0:
                await asyncio.sleep(self._chunk_delay)
            yield self._data[off : off + chunk_size]

    async def aclose(self) -> None:
        if not self.closed:
            self.closed = True
            self._tracker["closed"] += 1


class _FakeParallelAsyncClient:
    def __init__(
        self,
        payload: bytes,
        *,
        window_delays: dict[int, float] | None = None,
        chunk_delay: float = 0.0,
        expire_once_at: int | None = None,
    ) -> None:
        self.payload = payload
        self.window_delays = window_delays or {}
        self.chunk_delay = chunk_delay
        self.expire_once_at = expire_once_at
        self.tracker: dict[str, Any] = {
            "opened": 0,
            "closed": 0,
            "active": 0,
            "max_active": 0,
            "ranges": [],
            "urls": [],
        }

    def build_request(self, method: str, url: str, headers: dict[str, str] | None = None):
        return SimpleNamespace(method=method, url=url, headers=dict(headers or {}))

    async def send(self, req: Any, stream: bool = True):
        _ = stream
        rng = str(req.headers.get("Range") or "")
        self.tracker["ranges"].append(rng)
        self.tracker["urls"].append(req.url)
        # 解析 bytes=start-end
        body_part = rng.split("=", 1)[1]
        s_str, e_str = body_part.split("-", 1)
        start = int(s_str)
        end = min(int(e_str), len(self.payload) - 1)

        if self.expire_once_at is not None and start >= self.expire_once_at and "fresh" not in req.url:
            return _FakeRangeResponse(status_code=403, headers={}, data=b"expired", tracker=self.tracker)

        self.tracker["active"] += 1
        self.tracker["max_active"] = max(self.tracker["max_active"], self.tracker["active"])
        try:
            delay = self.window_delays.get(start, 0.0)
            if delay > 0:
                await asyncio.sleep(delay)
        finally:
            self.tracker["active"] -= 1

        seg = self.payload[start : end + 1]
        return _FakeRangeResponse(
            status_code=206,
            headers={
                "content-type": "video/x-matroska",
                "content-range": f"bytes {start}-{end}/{len(self.payload)}",
                "content-length": str(len(seg)),
                "accept-ranges": "bytes",
            },
            data=seg,
            chunk_delay=self.chunk_delay,
            tracker=self.tracker,
        )


def test_quark_parallel_windowed_prefetch_ordered_and_stats(monkeypatch):
    """N=4 并行预取在乱序完成下仍严格按 offset 拼接，且 /api/dl2/stats 记录 parallel_windows/prefetch_bytes。"""
    # 构造 512 KiB 确定性测试流，按 64 KiB 切 8 个窗口
    win = 64 * 1024
    total_size = 8 * win
    source = bytes((i * 31 + (i >> 8)) & 0xFF for i in range(total_size))

    # 故意让窗口 1 比窗口 2/3/4 慢，验证乱序完成后仍严格按序输出且并发度 > 1
    fake_client = _FakeParallelAsyncClient(
        source,
        window_delays={win: 0.08, 2 * win: 0.01, 3 * win: 0.01, 4 * win: 0.01},
    )
    monkeypatch.setenv("DL2_PROXY_PARALLEL", "4")

    before_stats = dl2_redirect.dl2_stats.snapshot()
    before_win_cnt = before_stats["parallel_windows"]
    before_prefetch_bytes = before_stats["prefetch_bytes"]

    async def _run():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=fake_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/demo4k.mkv",
            upstream_url="https://cdn.quark.test/video.mkv",
            base_headers={"User-Agent": "test"},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
        )
        assert resp.status_code == 206
        assert resp.headers.get("X-DL2-Parallel") == "4"
        assert resp.headers.get("X-DL2-Range-Cache") == "windowed"
        out = bytearray()
        async for chunk in resp.body_iterator:
            out.extend(chunk)
        return bytes(out)

    received = asyncio.run(_run())
    assert received == source
    assert fake_client.tracker["max_active"] >= 2
    assert fake_client.tracker["opened"] == fake_client.tracker["closed"]

    after_stats = dl2_redirect.dl2_stats.snapshot()
    assert after_stats["parallel_windows"] >= before_win_cnt + 7
    assert after_stats["prefetch_bytes"] >= before_prefetch_bytes + 7 * win
    assert after_stats["proxy_cache"]["proxy_parallel"] == 4


def test_quark_parallel_client_disconnect_cancels_all_tasks_without_leak(monkeypatch):
    """客户端中途断连时，所有并行预取任务立刻取消，全部上游连接均被 aclose() 释放。"""
    win = 64 * 1024
    source = b"A" * (10 * win)
    fake_client = _FakeParallelAsyncClient(
        source,
        window_delays={i * win: 0.05 for i in range(1, 10)},
        chunk_delay=0.01,
    )
    monkeypatch.setenv("DL2_PROXY_PARALLEL", "4")

    async def _run():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=fake_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/cancel.mkv",
            upstream_url="https://cdn.quark.test/cancel.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
        )
        ait = resp.body_iterator
        first_chunk = await ait.__anext__()
        assert len(first_chunk) > 0
        await ait.aclose()

    asyncio.run(_run())
    assert fake_client.tracker["opened"] > 0
    assert fake_client.tracker["opened"] == fake_client.tracker["closed"]


def test_quark_parallel_single_flight_url_refresh_and_serial_compat(monkeypatch):
    """多路并发同时遇 403 仅触发一次 refresh_upstream；DL2_PROXY_PARALLEL=1 时保持纯串行兼容。"""
    win = 32 * 1024
    source = bytes((i * 17) & 0xFF for i in range(6 * win))
    fake_client = _FakeParallelAsyncClient(
        source,
        window_delays={i * win: 0.01 for i in range(1, 6)},
        expire_once_at=win,
    )
    refresh_calls = {"n": 0}

    def _refresh():
        refresh_calls["n"] += 1
        return ("https://cdn.quark.test/fresh.mkv", (("User-Agent", "fresh"),))

    monkeypatch.setenv("DL2_PROXY_PARALLEL", "4")

    async def _run_parallel():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=fake_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/refresh.mkv",
            upstream_url="https://cdn.quark.test/old.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
            refresh_upstream=_refresh,
        )
        buf = bytearray()
        async for chunk in resp.body_iterator:
            buf.extend(chunk)
        return bytes(buf)

    out = asyncio.run(_run_parallel())
    assert out == source
    assert refresh_calls["n"] == 1
    assert fake_client.tracker["opened"] == fake_client.tracker["closed"]

    # DL2_PROXY_PARALLEL=1 保持原串行分支（无 X-DL2-Parallel 响应头，支持中段 seek）
    monkeypatch.setenv("DL2_PROXY_PARALLEL", "1")
    serial_client = _FakeParallelAsyncClient(source)

    async def _run_serial_seek():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=serial_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/serial.mkv",
            upstream_url="https://cdn.quark.test/serial.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=win,
            req_end=None,
            window_bytes=win,
        )
        assert resp.status_code == 206
        assert "X-DL2-Parallel" not in resp.headers
        assert resp.headers.get("content-range") == f"bytes {win}-{len(source) - 1}/{len(source)}"
        buf = bytearray()
        async for chunk in resp.body_iterator:
            buf.extend(chunk)
        return bytes(buf)

    assert asyncio.run(_run_serial_seek()) == source[win:]
    assert serial_client.tracker["max_active"] == 1


# ==============================================================================
# 3. 移动 139 CAS 秒传：严格对齐 OpenList drivers/139 /hcy/file/create 协议
# ==============================================================================


def test_cloud139_rapid_upload_payload_aligned_with_openlist():
    """验证 53.3 GB 蓝光原盘分片与 payload 严格对齐 OpenList drivers/139，修复 00010002。"""
    big_size = 53327626882  # issue-cas-139.md 实测 53.3 GB 文件
    parts = cas_rapid_upload._build_cloud139_part_infos(big_size)
    assert len(parts) == 100
    assert sum(p["partSize"] for p in parts) == big_size
    assert parts[0] == {
        "partNumber": 1,
        "partSize": 512 * 1024 * 1024,
        "parallelHashCtx": {"partOffset": 0},
    }
    assert parts[-1]["partNumber"] == 100
    assert parts[-1]["parallelHashCtx"]["partOffset"] == 99 * 512 * 1024 * 1024
    for p in parts:
        assert set(p.keys()) == {"partNumber", "partSize", "parallelHashCtx"}
        assert "start" not in p
        assert "end" not in p

    # <= 30 GiB 文件按 100 MiB 分片；0 字节文件 1 片且同样无 start/end
    mid_parts = cas_rapid_upload._build_cloud139_part_infos(250 * 1024 * 1024)
    assert [p["partSize"] for p in mid_parts] == [100 * 1024 * 1024, 100 * 1024 * 1024, 50 * 1024 * 1024]
    zero_parts = cas_rapid_upload._build_cloud139_part_infos(0)
    assert zero_parts == [{"partNumber": 1, "partSize": 0, "parallelHashCtx": {"partOffset": 0}}]

    # 验证 _rapid_cloud139 实际发出的 payload 字段
    captured: list[tuple[str, dict[str, Any], str]] = []

    class _Fake139:
        DRIVE_TYPE = "cloud139"
        is_active = True

        def mkdir(self, _p: str):
            return {"code": 0, "data": {"fid": "dir_139_ok"}}

        def _personal_kd_post(self, path: str, body: dict[str, Any], sign_catalog_id: str = "/"):
            captured.append((path, dict(body), sign_catalog_id))
            return {"rapidUpload": True, "exist": False, "fileId": "fid_139_hit", "fileName": body["name"]}

    hashes = cas_rapid_upload.FileHashes(
        size=big_size,
        md5="",
        sha1="",
        sha256="833C12CA3612359D00EBEE61F7AAD4158EF32039A5802C702286780A5822D9ED",
        pre_sha1="",
        pre_md5="",
        slice_md5="",
    )
    res = cas_rapid_upload._rapid_cloud139(
        _Fake139(),
        parent_path="/_legacy_casx/movies",
        file_name="007：大战皇家赌场.2006.mkv",
        hashes=hashes,
    )
    assert res.matched is True
    assert res.file_id == "fid_139_hit"
    assert len(captured) == 1
    path, payload, sign_id = captured[0]
    assert path == "/hcy/file/create"
    assert sign_id == "dir_139_ok"
    assert payload["contentType"] == "application/octet-stream"
    assert payload["parallelUpload"] is False
    assert payload["contentHash"] == hashes.sha256.lower()
    assert payload["contentHashAlgorithm"] == "SHA256"
    assert payload["fileRenameMode"] == "auto_rename"
    assert len(payload["partInfos"]) == 100
    assert "start" not in payload["partInfos"][0]
    assert "end" not in payload["partInfos"][0]


# ==============================================================================
# 4. v2.39.7 审计收口回归：Major-1/2/3/4 与 Minor-1/2/3/4
# ==============================================================================


def test_major1_parallel_cancel_during_refresh_zero_leak(monkeypatch):
    """Major-1: 客户端在并行任务阻塞于 refresh_lock/refresh_upstream 时取消，0 条上游连接泄漏。"""
    win = 1024
    source = b"Z" * (4 * win)
    refresh_entered = threading.Event()
    release_refresh = threading.Event()

    def _blocking_refresh():
        refresh_entered.set()
        release_refresh.wait(timeout=2.0)
        return ("https://cdn.quark.test/fresh.mkv", ())

    fake_client = _FakeParallelAsyncClient(source, expire_once_at=win)
    monkeypatch.setenv("DL2_PROXY_PARALLEL", "3")

    async def _run():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=fake_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/m1.mkv",
            upstream_url="https://cdn.quark.test/old.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
            refresh_upstream=_blocking_refresh,
        )
        ait = resp.body_iterator
        first = await ait.__anext__()
        assert len(first) > 0
        # 等后台 3 路全部遇 403 并进入 refresh_lock / refresh_upstream
        for _ in range(40):
            if refresh_entered.is_set() and fake_client.tracker["opened"] >= 4:
                break
            await asyncio.sleep(0.01)
        await ait.aclose()
        release_refresh.set()

    try:
        asyncio.run(_run())
    finally:
        release_refresh.set()

    assert fake_client.tracker["opened"] >= 4
    assert fake_client.tracker["opened"] == fake_client.tracker["closed"]


def test_major2_parallel_refresh_failure_single_flight_no_herd(monkeypatch):
    """Major-2: 4 路并发同时遇 403 且刷链失败时，仅触发 1 次 refresh_upstream 与 1 次 on_auth_error。"""
    win = 1024
    source = b"Q" * (5 * win)
    refresh_calls = {"n": 0}
    auth_err_calls = {"n": 0}

    def _failing_refresh():
        refresh_calls["n"] += 1
        return ("", ())

    fake_client = _FakeParallelAsyncClient(
        source,
        window_delays={i * win: 0.01 for i in range(1, 5)},
        expire_once_at=win,
    )
    monkeypatch.setenv("DL2_PROXY_PARALLEL", "4")

    async def _run():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=fake_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/m2.mkv",
            upstream_url="https://cdn.quark.test/old.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
            on_auth_error=lambda: auth_err_calls.__setitem__("n", auth_err_calls["n"] + 1),
            refresh_upstream=_failing_refresh,
        )
        async for _ in resp.body_iterator:
            pass

    asyncio.run(_run())
    assert refresh_calls["n"] == 1
    assert auth_err_calls["n"] == 1
    assert fake_client.tracker["opened"] == fake_client.tracker["closed"]


def test_major3_parallel_short_read_resumes_and_content_range_validation(monkeypatch):
    """Major-3 & Minor-3: 窗内短读自动续拉不截断；Content-Range 起点失配拒收；单窗不输出 X-DL2-Parallel。"""
    win = 1024
    source = bytes((i * 29 + 7) & 0xFF for i in range(4 * win))

    class _ShortReadClient(_FakeParallelAsyncClient):
        def __init__(self, payload: bytes, *, bad_cr_at: int | None = None) -> None:
            super().__init__(payload)
            self.shorted_once = False
            self.bad_cr_at = bad_cr_at

        async def send(self, req: Any, stream: bool = True):
            _ = stream
            rng = str(req.headers.get("Range") or "")
            body_part = rng.split("=", 1)[1]
            s_str, e_str = body_part.split("-", 1)
            start = int(s_str)
            end = min(int(e_str), len(self.payload) - 1)
            seg = self.payload[start : end + 1]
            if start == win and not self.shorted_once:
                self.shorted_once = True
                seg = seg[:400]  # 模拟 CDN 窗内提前收流（只回 400 B）
            cr_start = (start + 13) if (self.bad_cr_at is not None and start == self.bad_cr_at) else start
            return _FakeRangeResponse(
                status_code=206,
                headers={
                    "content-type": "video/x-matroska",
                    "content-range": f"bytes {cr_start}-{end}/{len(self.payload)}",
                    "content-length": str(len(seg)),
                    "accept-ranges": "bytes",
                },
                data=seg,
                tracker=self.tracker,
            )

    monkeypatch.setenv("DL2_PROXY_PARALLEL", "4")
    short_client = _ShortReadClient(source)

    async def _run_short():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=short_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/m3.mkv",
            upstream_url="https://cdn.quark.test/m3.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
        )
        out = bytearray()
        async for chunk in resp.body_iterator:
            out.extend(chunk)
        return resp, bytes(out)

    resp_ok, received = asyncio.run(_run_short())
    assert resp_ok.headers.get("X-DL2-Parallel") == "4"
    assert received == source
    assert short_client.tracker["opened"] == short_client.tracker["closed"]

    # Content-Range 起点不匹配时必须中止，不拼接错位字节
    bad_cr_client = _ShortReadClient(source, bad_cr_at=win)

    async def _run_bad_cr():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=bad_cr_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/m3_bad.mkv",
            upstream_url="https://cdn.quark.test/m3_bad.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
        )
        out = bytearray()
        async for chunk in resp.body_iterator:
            out.extend(chunk)
        return bytes(out)

    bad_out = asyncio.run(_run_bad_cr())
    assert len(bad_out) == win  # 仅首窗，第二窗错位被拒收
    assert bad_cr_client.tracker["opened"] == bad_cr_client.tracker["closed"]

    # Minor-3: 单窗即覆盖全部 target_end 时（0 并发任务）不输出 X-DL2-Parallel 头
    small_client = _FakeParallelAsyncClient(source[:win])

    async def _run_single_win():
        resp = await dl2_stream_proxy._proxy_windowed_stream_response(
            client=small_client,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="Movies/single.mkv",
            upstream_url="https://cdn.quark.test/single.mkv",
            base_headers={},
            extra_headers={},
            range_mode="open",
            start=0,
            req_end=None,
            window_bytes=win,
        )
        out = bytearray()
        async for chunk in resp.body_iterator:
            out.extend(chunk)
        return resp, bytes(out)

    resp_single, single_bytes = asyncio.run(_run_single_win())
    assert "X-DL2-Parallel" not in resp_single.headers
    assert single_bytes == source[:win]


def test_major4_migrate_legacy_cas_outside_media_base_and_download_error_surface(db_session, tmp_path, monkeypatch):
    """Major-4: /cas/ 未在 media_base_path 内时 migrate-legacy 可直达定位，下载失败不伪报 not_found。"""
    import base64
    from datetime import datetime, timezone
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import native_cas

    legacy_manifest = {
        "name": "父子刑警.S01E01.mkv",
        "size": 523134876,
        "md5": "d41d8cd98f00b204e9800998ecf8427e",
        "sliceMd5": "d41d8cd98f00b204e9800998ecf8427e",
        "sha1": "da39a3ee5e6b4b0d3255bfef95601890afd80709",
        "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    }
    raw_sidecar = base64.b64encode(json.dumps(legacy_manifest, ensure_ascii=False).encode("utf-8"))

    acc189 = DriveAccount(
        name="天翼测试",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=demo",
        config_json=json.dumps({"strm_scan_path": "/媒体库,/转存目录"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        is_default=True,
    )
    db_session.add(acc189)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc189.id,
            drive_type="cloud189",
            parent_fid="d_cas",
            fid="fid_cas_s01e01",
            full_path="/cas/189test/父子刑警.S01E01.mkv.cas",
            name="父子刑警.S01E01.mkv.cas",
            is_dir=False,
            size=len(raw_sidecar),
            scanned_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    def _ensure_store(create: bool = True):
        p = tmp_path / "cas_store_m4"
        if create:
            p.mkdir(parents=True, exist_ok=True)
        return p

    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", _ensure_store)
    monkeypatch.setattr(
        dl2_redirect,
        "_resolve_drive_link",
        lambda db, acc, dkey, norm, cached_fid="", candidates=None: SimpleNamespace(
            url="https://cdn.189.test/sidecar.cas",
            upstream_headers=(),
        ),
    )

    class _FakeResp:
        def __init__(self, status_code: int, body: bytes) -> None:
            self.status_code = status_code
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_content(self, chunk_size: int = 8192):
            yield self._body

    # 1) 上游下载返回 502 时：严格区分 download_failed，绝不伪报 not_found
    monkeypatch.setattr(native_cas.requests, "get", lambda *a, **kw: _FakeResp(502, b"bad gateway"))
    res_502 = native_cas.resolve_or_convert_legacy_cas_from_cloud(
        db_session,
        "189test/父子刑警.S01E01.mkv.cas",
        cas_root_dir="cas",
        preferred_drive="189",
        allow_rapid_materialize=False,
    )
    assert res_502["ok"] is False
    assert res_502["format"] == "download_failed"
    assert "HTTP 502" in res_502["reason"]

    # 2) 下载恢复正常后，migrate_legacy_casx_files 无需 /cas 在 media_base_path 内即可直接命中并秒传转换
    monkeypatch.setattr(native_cas.requests, "get", lambda *a, **kw: _FakeResp(200, raw_sidecar))
    monkeypatch.setattr(native_cas.AdapterFactory, "create_adapter", lambda *a, **kw: SimpleNamespace(is_active=True))
    monkeypatch.setattr(
        cas_rapid_upload,
        "attempt_rapid_upload",
        lambda *a, **kw: cas_rapid_upload.RapidUploadResult(
            drive_type="cloud189",
            matched=True,
            file_id="189_rapid_ok_fid",
            remote_path="/cas/_legacy_casx/189test/父子刑警.S01E01.mkv",
        ),
    )
    mig = native_cas.migrate_legacy_casx_files(db_session, dry_run=False, limit=1)
    assert mig["converted"] == 1
    assert mig["failed"] == 0
    assert native_cas.has_playable_local_cas_manifest("189test/父子刑警.S01E01.mkv.cas", cas_root_dir="cas") is True


def test_minor1_reverse_proxy_preserves_content_length_for_uncompressed_head_and_206():
    """Minor-1: 未压缩 HEAD / 206 透传必须保留 Content-Length，压缩响应剥离 Content-Encoding 与 Content-Length。"""
    full_body = b"0123456789abcdefghij"

    class _MediaHandler(BaseHTTPRequestHandler):
        def do_HEAD(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(full_body)))
            self.end_headers()

        def do_GET(self):  # noqa: N802
            part = full_body[:10]
            self.send_response(206)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Range", f"bytes 0-9/{len(full_body)}")
            self.send_header("Content-Length", str(len(part)))
            self.end_headers()
            self.wfile.write(part)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    up_port = _pick_free_port()
    httpd = HTTPServer(("127.0.0.1", up_port), _MediaHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        proxy_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {"target_url": f"http://127.0.0.1:{up_port}", "type": "generic"},
            networks=[],
        )

        async def _call():
            transport = httpx.ASGITransport(app=proxy_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://proxy.local") as client:
                r_head = await client.head("/Videos/1/stream.mkv")
                r_206 = await client.get("/Videos/1/stream.mkv", headers={"Range": "bytes=0-9"})
                return r_head, r_206

        r_head, r_206 = asyncio.run(_call())
        assert r_head.status_code == 200
        assert r_head.headers.get("content-length") == str(len(full_body))
        assert r_206.status_code == 206
        assert r_206.headers.get("content-length") == "10"
        assert r_206.content == full_body[:10]
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2.0)


def test_minor2_and_minor4_validate_proxy_targets_and_health_probe(db_session, monkeypatch):
    """Minor-2 & Minor-4: 保存期拦截保留/非法端口并兼容旧字段；探针统计真实 listening 数并在有 last_error 时降级。"""
    from app.core.errors import ApiError
    from app.services.dl302_settings import validate_proxy_targets

    # 1) 兼容旧 url + listen_port 入参并统一序列化（使用局域网 IP 符合 P0 SSRF 防回环策略）
    out_json = validate_proxy_targets(
        [{"name": "emby", "type": "emby", "url": "http://192.168.1.50:8096", "listen_port": 8097}]
    )
    items = json.loads(out_json or "[]")
    assert len(items) == 1
    assert items[0]["target_url"] == "http://192.168.1.50:8096"
    assert items[0]["listen_addr"] == ":8097"

    # 2) 保存阶段即拦截保留端口（5115/8000）与越界端口
    for bad_addr in (":5115", ":8000", ":80", ":70000"):
        with pytest.raises(ApiError) as exc_info:
            validate_proxy_targets(
                [{"name": "bad", "type": "emby", "target_url": "http://192.168.1.50:8096", "listen_addr": bad_addr}]
            )
        assert exc_info.value.code == "DL302_PROXY_TARGET_LISTEN_ADDR_INVALID"

    # 3) _STATE_LOCK 为 RLock 且 get_reverse_proxy_status 持锁可重入
    assert isinstance(dl2_reverse_proxy._STATE_LOCK, type(threading.RLock()))
    with dl2_reverse_proxy._STATE_LOCK:
        st = dl2_reverse_proxy.get_reverse_proxy_status()
        assert "listeners" in st

    # 4) Minor-4: /api/health/probes 反代启用且存在 last_error 时如实降级并统计真实 listening 数
    from app.api.routes import health as health_route

    monkeypatch.setattr(
        dl2_reverse_proxy,
        "get_reverse_proxy_status",
        lambda: {
            "enabled": True,
            "running": False,
            "listeners": [
                {"port": 8097, "listening": True, "error": None},
                {"port": 8098, "listening": False, "error": "bind failed"},
            ],
            "last_error": "端口 8098 绑定失败",
        },
    )

    res_probes = health_route.health_probes(refresh=False, db=db_session, current=None)  # type: ignore[arg-type]
    dl_probe = next(p for p in res_probes["probes"] if p["key"] == "dl302")
    assert dl_probe["ok"] is False
    assert "监听 1/2 端口" in dl_probe["message"]
    assert "端口 8098 绑定失败" in dl_probe["message"]
    assert res_probes["ok"] is False
