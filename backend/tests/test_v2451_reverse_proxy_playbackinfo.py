"""v2.45.1 回归测试：8097 Emby/Jellyfin 反代 PlaybackInfo 改写、strm_path_map 映射与 Lucky X-Forwarded-For 真实 IP 识别。"""

from __future__ import annotations

import asyncio
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import socket
import threading
from types import SimpleNamespace
from typing import Any

import httpx

from app.services import dl2_redirect, dl2_reverse_proxy
from app.services.dl302_settings import parse_proxy_targets_json, validate_proxy_targets


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_parse_and_map_strm_path_map_and_fallback(tmp_path: Path):
    """支持多行 => / -> / = 映射（最长前缀优先），以及未配置时按 StrmRootDir 根名自动回退。"""
    local_root = tmp_path / "strm"
    movie_dir = local_root / "电影"
    movie_dir.mkdir(parents=True)
    strm_file = movie_dir / "Demo.strm"
    strm_file.write_text("http://192.168.9.117:5116/dl2/189/电影/Demo.mkv?token=abc123\n", encoding="utf-8")

    # 1) 显式前缀映射（最长前缀优先）
    raw_map = f"""
    # comment line
    /media => /wrong
    /media/strm => {local_root.as_posix()}
    """
    parsed_map = dl2_reverse_proxy.parse_strm_path_map(raw_map)
    assert parsed_map[0][0] == "/media/strm"

    res = dl2_reverse_proxy.extract_dl_target_from_strm_file(
        "/media/strm/电影/Demo.strm",
        strm_path_map=raw_map,
    )
    assert res == ("189", "电影/Demo.mkv")

    # 2) 未填映射时，通过 fallback_strm_root 自动匹配 `/strm/` 片段
    res_fb = dl2_reverse_proxy.extract_dl_target_from_strm_file(
        "/mnt/user/strm/电影/Demo.strm",
        strm_path_map="",
        fallback_strm_root=local_root.as_posix(),
    )
    assert res_fb == ("189", "电影/Demo.mkv")


def test_resolve_proxy_client_ip_behind_lucky_and_anti_spoof():
    """Lucky/Nginx 内网前置反代采信 X-Forwarded-For 右起首个公网 IP；公网直连不采信伪造 XFF。"""
    nets = dl2_reverse_proxy._parse_cidrs(["192.168.0.0/16", "172.16.0.0/12", "127.0.0.0/8"])

    def _mk_req(peer: str, headers: dict[str, str]):
        return SimpleNamespace(
            client=SimpleNamespace(host=peer),
            headers={k.lower(): v for k, v in headers.items()},
        )

    # 1) 手机 5G -> Lucky (192.168.9.117) -> Docker :8097 (peer=172.17.0.1)
    ip_wan = dl2_reverse_proxy.resolve_proxy_client_ip(
        _mk_req("172.17.0.1", {"x-forwarded-for": "223.104.5.6"}),
        nets,
    )
    assert ip_wan == "223.104.5.6"
    assert dl2_reverse_proxy.is_client_intranet(ip_wan, nets) is False

    # 2) 家里 Wi-Fi (192.168.9.88) -> Lucky -> :8097
    ip_lan = dl2_reverse_proxy.resolve_proxy_client_ip(
        _mk_req("172.17.0.1", {"x-forwarded-for": "192.168.9.88"}),
        nets,
    )
    assert ip_lan == "192.168.9.88"
    assert dl2_reverse_proxy.is_client_intranet(ip_lan, nets) is True

    # 3) 公网直连伪造 XFF 为内网 IP：必须忽略 XFF 防止绕过
    ip_spoof = dl2_reverse_proxy.resolve_proxy_client_ip(
        _mk_req("8.8.8.8", {"x-forwarded-for": "192.168.1.10"}),
        nets,
    )
    assert ip_spoof == "8.8.8.8"
    assert dl2_reverse_proxy.is_client_intranet(ip_spoof, nets) is False


def test_playback_info_rewrite_wan_vs_lan_and_stream_307_hijack(tmp_path: Path, monkeypatch):
    """端到端模拟 Lucky → :8097 → Emby：
    1) 外网 POST /emby/Items/{id}/PlaybackInfo（含 gzip 响应）自动改写 .strm 媒体源，关闭 DirectPlay 并脱敏内网 IP；
    2) 本地非 .strm 媒体源原样透传不被改写；
    3) 内网客户端（XFF=192.168.9.88）旁路不改写 PlaybackInfo；
    4) 外网随后请求 /emby/Videos/{id}/stream 经 strm_path_map 映射后 307 劫持直连网盘 CDN。
    """
    local_root = tmp_path / "strm"
    (local_root / "电影").mkdir(parents=True)
    (local_root / "电影" / "Interstellar.strm").write_text(
        "http://192.168.9.117:5116/dl2/189/电影/Interstellar.mkv?token=secret_tok\n",
        encoding="utf-8",
    )

    class _FakeEmbyHandler(BaseHTTPRequestHandler):
        def _send_json(self, obj: dict[str, Any], *, compress: bool = False):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            body = gzip.compress(raw) if compress else raw
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if compress:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            if "/Items/42/PlaybackInfo" in self.path:
                self._send_json(
                    {
                        "PlaySessionId": "sess-99",
                        "MediaSources": [
                            {
                                "Id": "ms-strm-url",
                                "Protocol": "Http",
                                "Path": "http://192.168.9.117:5116/dl2/189/电影/Interstellar.mkv?token=secret_tok",
                                "SupportsDirectPlay": True,
                                "SupportsDirectStream": False,
                                "IsRemote": True,
                            },
                            {
                                "Id": "ms-local-disk",
                                "Protocol": "File",
                                "Path": "/mnt/local/HomeVideo.mp4",
                                "SupportsDirectPlay": True,
                                "SupportsDirectStream": True,
                                "IsRemote": False,
                            },
                        ],
                    },
                    compress=True,
                )
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/Items?"):
                self._send_json(
                    {
                        "Items": [
                            {
                                "Id": "42",
                                "Path": "/emby-media/strm/电影/Interstellar.strm",
                                "MediaSources": [
                                    {"Id": "ms-strm-url", "Path": "/emby-media/strm/电影/Interstellar.strm"}
                                ],
                            }
                        ]
                    }
                )
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    up_port = _pick_free_port()
    httpd = HTTPServer(("127.0.0.1", up_port), _FakeEmbyHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    monkeypatch.setattr(dl2_redirect, "get_dl2_playback_options", lambda db: {})
    monkeypatch.setattr(
        dl2_redirect,
        "resolve_for_redirect",
        lambda db, dk, rp, **kw: (
            SimpleNamespace(mode="redirect", url="https://cdn.189.example/video.mkv?sig=ok", size=123456),
            "hit",
            1.0,
            0.0,
        ),
    )

    try:
        nets = dl2_reverse_proxy._parse_cidrs(["192.168.0.0/16", "172.16.0.0/12", "127.0.0.0/8"])
        proxy_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {
                "target_url": f"http://127.0.0.1:{up_port}",
                "type": "emby",
                "strm_path_map": f"/emby-media/strm => {local_root.as_posix()}",
                "rewrite_playback_info": True,
                "bypass_intranet": True,
            },
            networks=nets,
            default_strm_root=local_root.as_posix(),
        )

        async def _run():
            transport = httpx.ASGITransport(app=proxy_app, client=("127.0.0.1", 54321))
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://proxy.local",
                follow_redirects=False,
            ) as client:
                r_wan = await client.post(
                    "/emby/Items/42/PlaybackInfo?api_key=embytok",
                    headers={"X-Forwarded-For": "223.104.9.9", "Accept-Encoding": "gzip"},
                    json={"DeviceProfile": {}},
                )
                r_lan = await client.post(
                    "/emby/Items/42/PlaybackInfo?api_key=embytok",
                    headers={"X-Forwarded-For": "192.168.9.88"},
                    json={"DeviceProfile": {}},
                )
                r_stream = await client.get(
                    "/emby/Videos/42/stream?Static=true&MediaSourceId=ms-strm-url&api_key=embytok",
                    headers={"X-Forwarded-For": "223.104.9.9"},
                )
                return r_wan, r_lan, r_stream

        r_wan, r_lan, r_stream = asyncio.run(_run())

        # 1) WAN PlaybackInfo 已被改写，内网 IP 与 secret_tok 被脱敏
        assert r_wan.status_code == 200
        assert r_wan.headers.get("x-cloudautostrm-proxy") == "playbackinfo-rewrite:1"
        assert "content-encoding" not in {k.lower() for k in r_wan.headers.keys()}
        wan_body = r_wan.json()
        ms_strm = wan_body["MediaSources"][0]
        ms_local = wan_body["MediaSources"][1]
        assert ms_strm["SupportsDirectPlay"] is False
        assert ms_strm["SupportsDirectStream"] is True
        assert ms_strm["Protocol"] == "File"
        assert ms_strm["IsRemote"] is False
        assert "192.168.9.117" not in ms_strm["Path"]
        assert "secret_tok" not in ms_strm["Path"]
        assert ms_strm["DirectStreamUrl"].startswith("/emby/Videos/42/stream.mkv?Static=true&MediaSourceId=ms-strm-url")
        assert "api_key=embytok" in ms_strm["DirectStreamUrl"]
        # 本地非 STRM 文件不被误改
        assert ms_local["SupportsDirectPlay"] is True
        assert ms_local["Path"] == "/mnt/local/HomeVideo.mp4"

        # 2) LAN PlaybackInfo 旁路直连，保持原样
        assert r_lan.status_code == 200
        assert "x-cloudautostrm-proxy" not in {k.lower() for k in r_lan.headers.keys()}
        assert r_lan.json()["MediaSources"][0]["SupportsDirectPlay"] is True

        # 3) WAN /emby/Videos/42/stream 命中 strm_path_map 后直接 302 跳网盘 CDN
        assert r_stream.status_code == 302
        assert r_stream.headers.get("location") == "https://cdn.189.example/video.mkv?sig=ok"
        assert r_stream.headers.get("x-cloudautostrm-proxy") == "302-hijack"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2.0)


def test_proxy_target_persistence_roundtrip_new_fields():
    """validate_proxy_targets + parse_proxy_targets_json 正确持久化 strm_path_map 与 rewrite_playback_info。"""
    raw_json = validate_proxy_targets(
        [
            {
                "name": "Emby 8097",
                "type": "emby",
                "target_url": "http://192.168.9.117:8096",
                "listen_addr": ":8097",
                "strm_path_map": "/media/strm => /strm",
                "rewrite_playback_info": False,
                "enabled": True,
            }
        ]
    )
    parsed = parse_proxy_targets_json(raw_json)
    assert len(parsed) == 1
    assert parsed[0]["strm_path_map"] == "/media/strm => /strm"
    assert parsed[0]["rewrite_playback_info"] is False
