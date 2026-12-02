"""v2.35.0（D-7 P0 + 路线 B）回归测试：
1. D-7 P0: 夸克/UC/光鸭流式反代将无 Range / 开放式 bytes=N- / 超大区间改写为上游有界窗口循环（8 MiB），
   完整校验 200 / 206 / 416、字节完整性、上游绝不收到无界 Range，以及中途 403 自动续链；
2. /dl2/ 同盘备用账号自动故障切换 + 连续 401/403 去重告警；
3. 自定义插件安全干跑测试（dry_run_custom_plugin）与最近 20 条运行日志环形缓冲区。
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.extensions.adapters.adapter_factory import AdapterFactory
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import custom_plugins, dl2_redirect, dl2_stream_proxy, plugins as plugins_svc


def test_d7_parse_client_range_for_windowing():
    win = 8 * 1024 * 1024
    assert dl2_stream_proxy.parse_client_range_for_windowing("", win) == ("full", 0, None)
    assert dl2_stream_proxy.parse_client_range_for_windowing("bytes=0-", win) == ("open", 0, None)
    assert dl2_stream_proxy.parse_client_range_for_windowing("bytes=1024-", win) == ("open", 1024, None)
    # 8 MiB 及以下的有界区间直接透传（零额外开销）
    assert dl2_stream_proxy.parse_client_range_for_windowing("bytes=0-8388607", win) == ("passthrough", 0, 8388607)
    assert dl2_stream_proxy.parse_client_range_for_windowing("bytes=0-1048575", win) == ("passthrough", 0, 1048575)
    # 超过窗口的大有界区间切窗口循环
    assert dl2_stream_proxy.parse_client_range_for_windowing("bytes=0-20000000", win) == ("bounded_large", 0, 20000000)
    # 后缀范围直接透传
    assert dl2_stream_proxy.parse_client_range_for_windowing("bytes=-65536", win) == ("passthrough", 0, None)


def test_d7_windowed_proxy_open_range_full_get_416_and_midstream_refresh(monkeypatch):
    # 构造 5 MiB 确定性测试数据，并将窗口设为 2 MiB（恰好切 3 段：2M + 2M + 1M）
    payload = bytes((i % 251) for i in range(5 * 1024 * 1024))
    total = len(payload)
    monkeypatch.setenv("DL2_PROXY_WINDOW_MB", "2")
    seen_upstream_ranges: list[str] = []
    fail_second_url_once = {"armed": False, "refreshed": 0}

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        rng = str(req.headers.get("range") or "")
        seen_upstream_ranges.append(rng)
        # 模拟播放中途第一条直链过期返回 403，触发 refresh_upstream 续链
        if fail_second_url_once["armed"] and "old-token" in str(req.url) and rng.startswith("bytes=2097152-"):
            return httpx.Response(403, content=b"expired")
        if not rng.startswith("bytes="):
            return httpx.Response(200, content=payload, headers={"Content-Length": str(total)})
        s_raw, e_raw = rng[6:].split("-", 1)
        start = int(s_raw)
        end = int(e_raw) if e_raw else total - 1
        if start >= total:
            return httpx.Response(416, headers={"Content-Range": f"bytes */{total}", "Accept-Ranges": "bytes"})
        end = min(end, total - 1)
        chunk = payload[start : end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={
                "Content-Type": "video/x-matroska",
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Accept-Ranges": "bytes",
            },
        )

    transport = httpx.MockTransport(_mock_handler)
    mock_client = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(dl2_stream_proxy, "_get_async_client", lambda: mock_client)

    mini_app = FastAPI()

    @mini_app.get("/play")
    async def _play(request: Request):
        def _refresh():
            fail_second_url_once["refreshed"] += 1
            return "https://cdn.quark.test/video.mkv?token=fresh-token", (("User-Agent", "test"),)

        return await dl2_stream_proxy.proxy_stream_response(
            request,
            drive_key="quark",
            clean_path="test/demo.mkv",
            fid="fid-d7",
            upstream_url="https://cdn.quark.test/video.mkv?token=old-token",
            upstream_headers=(("User-Agent", "test"),),
            extra_headers={"X-DL2-Drive": "quark"},
            is_head=False,
            refresh_upstream=_refresh,
        )

    client = TestClient(mini_app)

    # 1) 无 Range GET -> 应切 3 段有界上游请求，客户端收到 200 OK + 完整 5 MiB
    seen_upstream_ranges.clear()
    r_full = client.get("/play")
    assert r_full.status_code == 200
    assert r_full.headers["content-length"] == str(total)
    assert "content-range" not in {k.lower() for k in r_full.headers}
    assert r_full.headers["x-dl2-range-cache"] == "windowed"
    assert r_full.content == payload
    assert seen_upstream_ranges == [
        "bytes=0-2097151",
        "bytes=2097152-4194303",
        "bytes=4194304-5242879",
    ]

    # 2) 开放式 Range: bytes=0- -> 206 + 精确 Content-Range + 绝不向上游发无终点 Range
    seen_upstream_ranges.clear()
    r_open = client.get("/play", headers={"Range": "bytes=0-"})
    assert r_open.status_code == 206
    assert r_open.headers["content-range"] == f"bytes 0-{total - 1}/{total}"
    assert r_open.headers["content-length"] == str(total)
    assert r_open.content == payload
    assert all("-" in r and not r.endswith("-") for r in seen_upstream_ranges)

    # 3) 中途偏移开放式 Range: bytes=3000000-
    seen_upstream_ranges.clear()
    r_mid = client.get("/play", headers={"Range": "bytes=3000000-"})
    assert r_mid.status_code == 206
    assert r_mid.headers["content-range"] == f"bytes 3000000-{total - 1}/{total}"
    assert r_mid.content == payload[3000000:]

    # 4) 越界 Range -> 416
    r_416 = client.get("/play", headers={"Range": f"bytes={total}-"})
    assert r_416.status_code == 416

    # 5) 播放中途第 2 段遇 403 -> 自动调用 refresh_upstream 续链无缝播完
    seen_upstream_ranges.clear()
    fail_second_url_once["armed"] = True
    fail_second_url_once["refreshed"] = 0
    r_refresh = client.get("/play", headers={"Range": "bytes=0-"})
    assert r_refresh.status_code == 206
    assert r_refresh.content == payload
    assert fail_second_url_once["refreshed"] == 1

    asyncio.run(mock_client.aclose())


def test_dl2_failover_backup_account_and_dedup_auth_alert(db_session):
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl2_redirect.dl2_account_router.reset()
    dl2_redirect.dl2_stats.reset()
    dl2_redirect.reset_dl2_auth_alert_state()

    acc1 = DriveAccount(
        name="天翼主号",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=expired",
        config_json='{"cookie":"COOKIE_LOGIN_USER=expired"}',
        enabled=True,
        is_default=True,
        priority=1,
        runtime_status="active",
    )
    acc2 = DriveAccount(
        name="天翼备号",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=valid",
        config_json='{"cookie":"COOKIE_LOGIN_USER=valid"}',
        enabled=True,
        is_default=False,
        priority=2,
        runtime_status="active",
    )
    db_session.add_all([acc1, acc2])
    db_session.commit()
    db_session.refresh(acc1)
    db_session.refresh(acc2)

    db_session.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc1.id, full_path="/电影/测试.mkv", name="测试.mkv", fid="fid_1", is_dir=False, size=1000
            ),
            DriveAccountLsdirCache(
                account_id=acc2.id, full_path="/电影/测试.mkv", name="测试.mkv", fid="fid_2", is_dir=False, size=1000
            ),
        ]
    )
    db_session.commit()

    bad_adapter = MagicMock()
    bad_adapter.get_download_url_by_fid.side_effect = RuntimeError("401 Unauthorized InvalidSessionKey")
    good_adapter = MagicMock()
    good_adapter.get_download_url_by_fid.return_value = "https://cdn.189.test/backup.mkv?Expires=4000000000"

    def _fake_create(drive_type, cookie, **kwargs):
        return bad_adapter if "expired" in str(cookie) else good_adapter

    with (
        patch.object(AdapterFactory, "create_adapter", side_effect=_fake_create),
        patch.object(
            dl2_redirect,
            "_resolve_189_final_cdn_url",
            return_value=("https://cdn.189.test/backup.mkv?Expires=4000000000", 1.0, 200),
        ),
    ):
        link, _, _, _ = dl2_redirect.resolve_for_redirect(db_session, "189", "电影/测试.mkv", nocache=True)
        assert link.account_id == acc2.id
        assert link.url.startswith("https://cdn.189.test/backup.mkv")
        snap = dl2_redirect.dl2_stats.snapshot()
        assert snap["failover_switches"] >= 1

    # 连续 3 次 401/403 触发 1 次告警，冷却期内重复触发去重不再重复发
    dl2_redirect.reset_dl2_auth_alert_state()
    assert dl2_redirect.record_dl2_auth_failure(acc1.id, "天翼主号", "189", "401", async_dispatch=False) is False
    assert dl2_redirect.record_dl2_auth_failure(acc1.id, "天翼主号", "189", "401", async_dispatch=False) is False
    assert dl2_redirect.record_dl2_auth_failure(acc1.id, "天翼主号", "189", "403", async_dispatch=False) is True
    # 冷却期内再连续 3 次不重复发
    assert dl2_redirect.record_dl2_auth_failure(acc1.id, "天翼主号", "189", "401", async_dispatch=False) is False
    assert dl2_redirect.record_dl2_auth_failure(acc1.id, "天翼主号", "189", "401", async_dispatch=False) is False
    assert dl2_redirect.record_dl2_auth_failure(acc1.id, "天翼主号", "189", "401", async_dispatch=False) is False


def test_custom_plugin_dry_run_and_runtime_logs(db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALLOW_CUSTOM_PLUGIN_UPLOAD", "1")
    src = b'''
class DemoDryRun:
    plugin_name = "demo_dry_run"
    plugin_version = "1.0.0"
    default_config = {"note": "hi"}
    is_active = True

    def __init__(self, **kwargs):
        self.note = kwargs.get("note", "")

    def task_before(self, tasklist, account):
        return tasklist

    def run(self, task, **kwargs):
        return task
'''
    item = plugins_svc.upload_custom_plugin(db_session, filename="demo_dry_run.py", raw_bytes=src, overwrite=True)
    db_session.commit()

    res = custom_plugins.dry_run_custom_plugin(db_session, kind="cas", plugin_key=item.plugin_key)
    assert res["ok"] is True
    assert res["is_active"] is True
    assert "task_before" in res["hooks"]
    assert res["task_before_tested"] is True

    logs_out = custom_plugins.get_custom_plugin_runtime_logs(item.plugin_key)
    assert logs_out["circuit_open"] is False
    assert len(logs_out["logs"]) >= 1
    assert logs_out["logs"][0]["hook"] == "dry_run"
    assert logs_out["logs"][0]["ok"] is True
