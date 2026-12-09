"""v2.60.0 Stage 2 零 Mock / 隔离库闭环测试：STRM 全平台客户端首播秒开优化（后端闭环，零迁移）。"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import socket
import threading
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from starlette.testclient import TestClient

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.services import (
    backup_restore,
    dl2_playback_probe,
    dl2_redirect,
    dl2_reverse_proxy,
    dl2_stream_proxy,
    mediainfo_sync,
    playback_accel,
)
from app.services.dl2_redirect_parts import prewarm as dl2_prewarm
from app.services.dl2_redirect_parts import primitives as dl2_primitives
from app.services.dl302_settings import parse_proxy_targets_json, validate_proxy_targets
from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_isolated_db(tmp_path: Path):
    db_path = tmp_path / "stage2_isolated.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionCls


def test_stage2_mediainfo_preprobe_jellyfin_fallback_gates_sidecar_and_backup_restore(tmp_path: Path, monkeypatch):
    """覆盖 2.1：Jellyfin /emby 404 回退、局部搜索禁全库、PlaybackInfo 防转码载荷、>50 硬门控、侧车落盘开关与 backup_restore。"""
    engine, SessionCls = _make_isolated_db(tmp_path)
    strm_root = tmp_path / "strm"
    show_dir = strm_root / "电视剧" / "庆余年" / "Season 01"
    show_dir.mkdir(parents=True)
    ep1 = show_dir / "庆余年.S01E01.strm"
    ep1.write_text("http://192.168.9.117:5116/dl2/115/电视剧/庆余年/Season 01/庆余年.S01E01.mkv\n", encoding="utf-8")

    observed: dict[str, Any] = {
        "paths": [],
        "playback_payloads": [],
        "auth_headers": [],
        "full_library_called": False,
    }

    class _FakeJellyfinHandler(BaseHTTPRequestHandler):
        def _send_json(self, obj: Any, status: int = 200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            observed["paths"].append(self.path)
            observed["auth_headers"].append(
                (self.headers.get("X-Emby-Token"), self.headers.get("Authorization"))
            )
            # 模拟 Jellyfin：所有 /emby/* 返回 404，强制验证自动回退无前缀路径
            if self.path.startswith("/emby/"):
                self.send_response(404)
                self.end_headers()
                return
            sp = urlsplit(self.path)
            qs = parse_qs(sp.query)
            if sp.path == "/Library/VirtualFolders":
                self._send_json([{"ItemId": "lib-tv", "Name": "剧集", "Locations": ["/media/strm"]}])
                return
            if sp.path == "/Users":
                self._send_json([{"Id": "jf-admin-1", "Policy": {"IsAdministrator": True}}])
                return
            if sp.path in ("/Items", "/Users/jf-admin-1/Items"):
                limit_val = int((qs.get("Limit") or ["0"])[0] or "0")
                start_val = int((qs.get("StartIndex") or ["0"])[0] or "0")
                if limit_val > 200 or start_val > 0:
                    observed["full_library_called"] = True
                self._send_json(
                    {
                        "Items": [
                            {
                                "Id": "item-ep1",
                                "Path": "/media/strm/电视剧/庆余年/Season 01/庆余年.S01E01.strm",
                                "MediaSources": [],
                            }
                        ]
                    }
                )
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            observed["paths"].append(f"POST {self.path}")
            if self.path.startswith("/emby/"):
                self.send_response(404)
                self.end_headers()
                return
            if self.path.startswith("/Items/item-ep1/PlaybackInfo"):
                observed["playback_payloads"].append(json.loads(raw.decode("utf-8")))
                self._send_json(
                    {
                        "MediaSources": [
                            {
                                "Container": "mkv",
                                "Size": 2_400_000_000,
                                "Bitrate": 8_500_000,
                                "RunTimeTicks": 27_000_000_000,
                                "MediaStreams": [
                                    {"Type": "Video", "Codec": "hevc", "Width": 3840, "Height": 2160, "BitRate": 8_000_000},
                                    {"Type": "Audio", "Codec": "aac", "Language": "chi", "Channels": 2},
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

    port = _pick_free_port()
    httpd = HTTPServer(("127.0.0.1", port), _FakeJellyfinHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(mediainfo_sync, "validate_outbound_url", lambda _u: None)

    try:
        with SessionCls() as db:
            db.add(
                ExternalMediaTarget(
                    name="Jellyfin-Test",
                    kind="jellyfin",
                    url=f"http://127.0.0.1:{port}",
                    token="jf_secret_tok",
                    enabled=True,
                )
            )
            db.commit()

            # 1) 硬门控：changed_count > 50 直接跳过，零网络请求
            res_gate = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=["电视剧/庆余年/Season 01/庆余年.S01E01.strm"],
                changed_count=51,
                strm_root_dir=strm_root.as_posix(),
                skip_delay=True,
                skip_sleep=True,
            )
            assert res_gate["skipped"] is True
            assert res_gate["reason"] == "too_many_changed_strm"
            assert observed["paths"] == []

            # 2) 正常增量预探测：命中 Jellyfin 404 回退、局部搜索（禁全库）、PlaybackInfo 载荷精确、落盘侧车
            res_ok = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=["电视剧/庆余年/Season 01/庆余年.S01E01.strm"],
                strm_root_dir=strm_root.as_posix(),
                skip_delay=True,
                skip_sleep=True,
            )
            assert res_ok["ok"] is True
            assert res_ok["skipped"] is False
            assert res_ok["probed"] == 1
            assert res_ok["probed_success"] == 1
            assert res_ok["sidecars_written"] == 1
            assert observed["full_library_called"] is False
            assert any(p.startswith("/emby/Library/VirtualFolders") for p in observed["paths"])
            assert any(p == "/Library/VirtualFolders" for p in observed["paths"])
            assert observed["playback_payloads"] == [
                {
                    "AutoOpenLiveStream": False,
                    "IsPlayback": False,
                    "EnableDirectPlay": True,
                    "EnableDirectStream": True,
                    "EnableTranscoding": False,
                }
            ]
            assert any(
                x_tok == "jf_secret_tok" and auth == 'MediaBrowser Token="jf_secret_tok"'
                for x_tok, auth in observed["auth_headers"]
            )
            sidecar = show_dir / "庆余年.S01E01-mediainfo.json"
            assert sidecar.exists()
            sc_data = json.loads(sidecar.read_text(encoding="utf-8"))
            assert sc_data["width"] == 3840
            assert sc_data["height"] == 2160
            assert sc_data["bit_rate"] == 8_500_000

            # 3) write_sidecar_json=False 时不落盘侧车
            sidecar.unlink()
            res_no_sc = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=["电视剧/庆余年/Season 01/庆余年.S01E01.strm"],
                strm_root_dir=strm_root.as_posix(),
                config_override={"write_sidecar_json": False},
                skip_delay=True,
                skip_sleep=True,
            )
            assert res_no_sc["probed_success"] == 1
            assert res_no_sc["sidecars_written"] == 0
            assert not sidecar.exists()

            # 4) backup_restore 声明式导出/导入回环 + 严格布尔校验
            mediainfo_sync.save_playback_first_play_config(
                db,
                {"mediainfo_preprobe_enabled": True, "max_batch_items": 10, "write_sidecar_json": False},
            )
            db.commit()
            exported = backup_restore.export_declarative_config(db)
            assert "playback_first_play_config" in exported["system_configs"]
            # 非法字符串布尔必须被拒绝
            bad_cfg = {
                "system_configs": {
                    "playback_first_play_config": {"mediainfo_preprobe_enabled": "false"},
                }
            }
            rejected = False
            try:
                backup_restore.import_declarative_config(db, bad_cfg, dry_run=True)
            except ValueError as exc:
                rejected = "布尔值" in str(exc)
            assert rejected is True
            # 合法导入通过
            good_cfg = {
                "system_configs": {
                    "playback_first_play_config": {
                        "mediainfo_preprobe_enabled": False,
                        "max_changed_strm_trigger": 40,
                        "max_batch_items": 12,
                        "delay_seconds": 8.0,
                        "interval_115_seconds": 3.5,
                        "interval_other_seconds": 2.5,
                        "write_sidecar_json": True,
                    }
                }
            }
            backup_restore.import_declarative_config(db, good_cfg, dry_run=False)
            db.commit()
            loaded = mediainfo_sync.load_playback_first_play_config(db)
            assert loaded["mediainfo_preprobe_enabled"] is False
            assert loaded["max_batch_items"] == 12
            assert loaded["interval_115_seconds"] == 3.5
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2.0)
        engine.dispose()


def test_stage2_post_ingest_mediainfo_isolation_and_prewarm_priority(tmp_path: Path, monkeypatch):
    """覆盖 PostIngestPipeline：mediainfo_preprobe 异常隔离不阻断下游 cas/prewarm，且优先预热新增 .strm URL。"""
    engine, SessionCls = _make_isolated_db(tmp_path)
    post_ingest_pipeline.reset_state()
    prewarm_order: list[tuple[str, str]] = []

    monkeypatch.setattr(
        mediainfo_sync,
        "preprobe_recent_strm_items",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("emby timeout boom")),
    )
    monkeypatch.setattr(
        "app.services.dl302_strm.load_effective_strm_config",
        lambda _db: {"strm_enabled": True, "strm_prefix_url": "http://127.0.0.1:5116", "strm_root_dir": str(tmp_path)},
    )
    monkeypatch.setattr(
        "app.services.dl302_strm.maybe_auto_generate_dl302_strm",
        lambda _db, **_kw: {
            "ok": True,
            "strm_root_dir": str(tmp_path),
            "added_files": 1,
            "updated_files": 0,
            "changed_dirs": ["剧集/新剧"],
            "changed_strm_paths": ["剧集/新剧/S01E01.strm"],
            "changed_urls": ["http://127.0.0.1:5116/dl2/189/剧集/新剧/S01E01.mkv"],
            "all_urls": [
                "http://127.0.0.1:5116/dl2/189/剧集/旧剧/S01E01.mkv",
                "http://127.0.0.1:5116/dl2/189/剧集/新剧/S01E01.mkv",
            ],
        },
    )
    monkeypatch.setattr(
        "app.services.dl2_redirect_parts.prewarm.prewarm_dl2_targets_sync",
        lambda targets, **_kw: prewarm_order.extend(targets) or len(targets),
    )

    try:
        with SessionCls() as db:
            res = post_ingest_pipeline.run_sync(
                PostIngestRequest(
                    account_id=0,
                    storage_kind="cloud",
                    want_strm=True,
                    want_sidecar=False,
                    want_nfo=False,
                    want_media_refresh=False,
                    want_mediainfo_preprobe=True,
                    want_cas=False,
                    want_prewarm=True,
                    prewarm_urls=["http://127.0.0.1:5116/dl2/189/剧集/旧剧/S01E01.mkv"],
                    force_prewarm_in_testing=True,
                ),
                db=db,
            )
            assert res["stages"]["mediainfo_preprobe"] == "failed"
            assert "emby timeout boom" in res["errors"]["mediainfo_preprobe"]
            # 下游 prewarm 不被阻断，且新增 .strm 排在第一位
            assert res["stages"]["prewarm"] == "ok"
            assert prewarm_order[0] == ("189", "剧集/新剧/S01E01.mkv")
    finally:
        post_ingest_pipeline.reset_state()
        engine.dispose()


def test_stage2_reverse_proxy_full_upgrade_0rtt_nonadmin_single_hop_and_ws(tmp_path: Path, monkeypatch):
    """覆盖 2.2：bypass_intranet/bypass_cidrs、force_wan=(not is_intranet)、/Items/{id}/File、转码尊重与后缀补全、
    0-RTT MediaSources 热缓存、非管理员双鉴权头 /emby/Items->/Items 回退、单跳反代(proxy/CORS/MixedContent)、
    302+no-store+RFC5987、下一集预热触发、真实流 UA LRU、以及 Starlette WebSocket 双工转发。"""
    dl2_reverse_proxy.clear_reverse_proxy_runtime_caches()
    local_root = tmp_path / "strm"
    (local_root / "剧集").mkdir(parents=True)
    (local_root / "剧集" / "Ep01.strm").write_text(
        "http://192.168.9.117:5116/dl2/115/剧集/Ep01.mkv?token=tok123\n",
        encoding="utf-8",
    )
    (local_root / "剧集" / "Ep02_uc.strm").write_text(
        "http://192.168.9.117:5116/dl2/uc/剧集/Ep02.mp4?token=tok123\n",
        encoding="utf-8",
    )

    # 1) 验证 bypass_intranet / bypass_cidrs 持久化校验往返
    persisted = validate_proxy_targets(
        [
            {
                "name": "Emby",
                "type": "emby",
                "target_url": "http://192.168.9.117:8096",
                "listen_addr": ":8097",
                "bypass_intranet": False,
                "bypass_cidrs": ["192.168.9.0/24"],
            }
        ]
    )
    parsed_t = parse_proxy_targets_json(persisted)
    assert parsed_t[0]["bypass_intranet"] is False
    assert parsed_t[0]["bypass_cidrs"] == ["192.168.9.0/24"]

    # 2) 验证 rewrite_emby_playback_info_payload：尊重转码 + 相对路径补后缀/MediaSourceId/api_key
    pb_in = {
        "PlaySessionId": "ps-1",
        "MediaSources": [
            {
                "Id": "ms-transcode",
                "Path": "http://192.168.9.117:5116/dl2/115/剧集/Ep01.mkv?token=sec",
                "SupportsDirectPlay": False,
                "SupportsDirectStream": False,
                "TranscodingUrl": "/emby/videos/10/master.m3u8?TranscodeReasons=AudioCodecNotSupported",
                "DirectStreamUrl": "/emby/Videos/10/stream?Static=true",
            },
            {
                "Id": "ms-direct",
                "Path": "http://192.168.9.117:5116/dl2/115/剧集/Ep01.mkv?token=sec",
                "SupportsDirectPlay": True,
                "SupportsDirectStream": True,
                "DirectStreamUrl": "/emby/Videos/10/stream?Static=true",
            },
        ],
    }
    rewritten_pb, cnt = dl2_reverse_proxy.rewrite_emby_playback_info_payload(
        pb_in,
        item_id="10",
        request_path="/emby/Items/10/PlaybackInfo",
        token="user_tok",
    )
    assert cnt == 1
    # 转码条目未被强改 DirectStreamUrl，但 Path 内网 IP/token 已脱敏
    ms_tc = rewritten_pb["MediaSources"][0]
    assert ms_tc["SupportsDirectStream"] is False
    assert ms_tc["DirectStreamUrl"] == "/emby/Videos/10/stream?Static=true"
    assert "192.168.9.117" not in ms_tc["Path"] and "sec" not in ms_tc["Path"]
    # 直连条目相对路径被补全 .mkv 后缀、MediaSourceId 与 api_key
    ms_dir = rewritten_pb["MediaSources"][1]
    assert ms_dir["DirectStreamUrl"].startswith("/emby/Videos/10/stream.mkv?")
    assert "MediaSourceId=ms-direct" in ms_dir["DirectStreamUrl"]
    assert "api_key=user_tok" in ms_dir["DirectStreamUrl"]

    # 3) 验证真实流 UA LRU 屏蔽扫描探针、记忆真实播放器 UA
    dl2_reverse_proxy.remember_real_stream_ua("203.0.113.5", "dev-1", "Lavf/60.3.100")
    assert dl2_reverse_proxy.get_remembered_stream_ua("203.0.113.5", "dev-1") == ""
    dl2_reverse_proxy.remember_real_stream_ua("203.0.113.5", "dev-1", "Infuse/7.7.2")
    assert dl2_reverse_proxy.get_remembered_stream_ua("203.0.113.5", "dev-1") == "Infuse/7.7.2"

    # 4) 端到端 Mock 上游 Emby（模拟 /emby/Items 404 回退 /Items + 校验非管理员双鉴权头）
    up_stats: dict[str, Any] = {"items_calls": 0, "items_auth_headers": []}

    class _UpstreamEmbyHandler(BaseHTTPRequestHandler):
        def _send_json(self, obj: Any):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            if n > 0:
                self.rfile.read(n)
            if "/Items/42/PlaybackInfo" in self.path:
                self._send_json(
                    {
                        "PlaySessionId": "s42",
                        "MediaSources": [
                            {
                                "Id": "ms-42",
                                "Path": "/emby-strm/剧集/Ep01.strm",
                                "SupportsDirectPlay": True,
                                "SupportsDirectStream": True,
                            }
                        ],
                    }
                )
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/emby/Items"):
                self.send_response(404)
                self.end_headers()
                return
            if self.path.startswith("/Items?"):
                up_stats["items_calls"] += 1
                up_stats["items_auth_headers"].append(
                    (self.headers.get("X-Emby-Token"), self.headers.get("Authorization"))
                )
                if "Ids=99" in self.path:
                    self._send_json(
                        {"Items": [{"Id": "99", "Path": "/emby-strm/剧集/Ep02_uc.strm", "MediaSources": []}]}
                    )
                    return
                self._send_json(
                    {"Items": [{"Id": "42", "Path": "/emby-strm/剧集/Ep01.strm", "MediaSources": []}]}
                )
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    up_port = _pick_free_port()
    httpd = HTTPServer(("127.0.0.1", up_port), _UpstreamEmbyHandler)
    t_http = threading.Thread(target=httpd.serve_forever, daemon=True)
    t_http.start()

    force_wan_seen: list[bool] = []
    prewarm_seen: list[dict[str, Any]] = []
    proxy_stream_seen: list[dict[str, Any]] = []

    def _fake_resolve_q(dk, pb_opts, *, client_ip="", force_wan=False):
        force_wan_seen.append(bool(force_wan))
        return ""

    def _fake_resolve_fresh(bind, dk, rp, **kw):
        if dk == "uc":
            return (
                SimpleNamespace(
                    mode="proxy",
                    url="https://uc-cdn.example/ep02.mp4",
                    size=4096,
                    fid="fid_uc_2",
                    account_id=8,
                    account_name="uc1",
                    upstream_headers=(),
                    proxy_url="",
                    quality="",
                ),
                "hit",
                1.0,
                0.0,
            )
        cdn_u = "http://plain-cdn.115.example/ep01.mkv" if "mixed" in str(kw.get("user_agent") or "") else "https://cdn.115.example/ep01.mkv"
        return (
            SimpleNamespace(
                mode="redirect",
                url=cdn_u,
                size=8192,
                fid="fid_115_1",
                account_id=7,
                account_name="115_a",
                upstream_headers=(),
                proxy_url="",
                quality="",
            ),
            "hit",
            1.0,
            0.0,
        )

    async def _fake_proxy_stream(request, **kw):
        proxy_stream_seen.append({"drive_key": kw["drive_key"], "extra": dict(kw["extra_headers"])})
        hdrs = dict(kw["extra_headers"])
        hdrs["Access-Control-Expose-Headers"] = "Content-Length, Content-Range, Accept-Ranges"
        from starlette.responses import Response

        return Response(content=b"STREAM_OK", status_code=200, headers=hdrs)

    monkeypatch.setattr(dl2_redirect, "get_dl2_playback_options", lambda db: {})
    monkeypatch.setattr(dl2_redirect, "resolve_effective_quark_quality", _fake_resolve_q)
    monkeypatch.setattr(dl2_redirect, "resolve_for_redirect_in_fresh_session", _fake_resolve_fresh)
    monkeypatch.setattr(
        dl2_redirect,
        "schedule_next_episode_prewarm",
        lambda **kw: prewarm_seen.append(kw) or True,
    )
    monkeypatch.setattr(dl2_stream_proxy, "proxy_stream_response", _fake_proxy_stream)

    try:
        nets = dl2_reverse_proxy._parse_cidrs(["192.168.0.0/16", "172.16.0.0/12", "127.0.0.0/8"])
        proxy_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {
                "target_url": f"http://127.0.0.1:{up_port}",
                "type": "emby",
                "strm_path_map": f"/emby-strm => {local_root.as_posix()}",
                "rewrite_playback_info": True,
                "bypass_intranet": False,
                "bypass_cidrs": ["192.168.9.0/24"],
            },
            networks=nets,
            default_strm_root=local_root.as_posix(),
        )

        async def _run_http():
            transport = httpx.ASGITransport(app=proxy_app, client=("172.17.0.1", 54321))
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://proxy.local",
                follow_redirects=False,
            ) as cli:
                # A) Docker bridge 172.17.0.1（不在 bypass_cidrs 192.168.9.0/24 内）必须正常走 302 劫持且 force_wan=False
                r_pb = await cli.post(
                    "/emby/Items/42/PlaybackInfo?api_key=fam_tok",
                    headers={"User-Agent": "Infuse/7.7"},
                    json={},
                )
                r_hot = await cli.get(
                    "/emby/Videos/42/stream.mkv?Static=true&MediaSourceId=ms-42&api_key=fam_tok",
                    headers={"User-Agent": "Infuse/7.7"},
                )
                # B) 192.168.9.88 命中 bypass_cidrs：旁路不改写 PlaybackInfo
                r_byp = await cli.post(
                    "/emby/Items/42/PlaybackInfo?api_key=fam_tok",
                    headers={"X-Forwarded-For": "192.168.9.88"},
                    json={},
                )
                # C) 冷未命中 /Items/99/File（UC proxy 驱动）：走 /emby/Items 404 -> /Items 双鉴权头，并单跳直出反代
                r_file_uc = await cli.get(
                    "/Items/99/File?api_key=fam_tok",
                    headers={"X-Forwarded-For": "223.104.9.9", "User-Agent": "Infuse/7.7"},
                )
                # D) 浏览器 Web 客户端命中无 CORS 115 CDN -> 单跳反代兜底
                r_browser = await cli.get(
                    "/emby/Videos/42/stream.mkv?MediaSourceId=ms-42&api_key=fam_tok",
                    headers={
                        "X-Forwarded-For": "223.104.9.9",
                        "Origin": "https://emby.myhome.example",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
                    },
                )
                # E) HTTPS 入口遇 http:// CDN 链接 -> Mixed Content 单跳反代兜底
                r_mixed = await cli.get(
                    "/emby/Videos/42/stream.mkv?MediaSourceId=ms-42&api_key=fam_tok",
                    headers={
                        "X-Forwarded-For": "223.104.9.9",
                        "X-Forwarded-Proto": "https",
                        "User-Agent": "CustomNative mixed/1.0",
                    },
                )
                return r_pb, r_hot, r_byp, r_file_uc, r_browser, r_mixed

        r_pb, r_hot, r_byp, r_file_uc, r_browser, r_mixed = asyncio.run(_run_http())

        # 验证 0-RTT 热缓存（r_hot 命中 PlaybackInfo 缓存，items_calls 应仅来自冷未命中的 item 99 = 1 次！）
        assert r_pb.status_code == 200
        assert r_pb.headers.get("x-cloudautostrm-proxy") == "playbackinfo-rewrite:1"
        assert r_hot.status_code == 302
        assert r_hot.headers.get("location") == "https://cdn.115.example/ep01.mkv"
        assert "no-store" in (r_hot.headers.get("cache-control") or "")
        assert r_hot.headers.get("pragma") == "no-cache"
        assert "filename*=" in (r_hot.headers.get("content-disposition") or "")
        # Docker bridge 172.17.0.1 是内网 IP，force_wan 应为 False（随后 WAN 请求为 True）
        assert force_wan_seen[0] is False
        assert force_wan_seen[1] is True
        # bypass_cidrs 生效
        assert "x-cloudautostrm-proxy" not in {k.lower() for k in r_byp.headers}
        # /Items/99/File 冷未命中仅打 1 次 /Items 且双带鉴权头，并单跳反代
        assert up_stats["items_calls"] == 1
        assert up_stats["items_auth_headers"][0] == ("fam_tok", 'MediaBrowser Token="fam_tok"')
        assert r_file_uc.status_code == 200
        assert r_file_uc.content == b"STREAM_OK"
        assert r_file_uc.headers.get("x-cloudautostrm-proxy") == "single-hop-proxy:drive-proxy"
        # 浏览器 CORS 兜底与 HTTPS Mixed Content 兜底均走单跳反代
        assert r_browser.status_code == 200
        assert r_browser.headers.get("x-cloudautostrm-proxy") == "single-hop-proxy:browser-cors"
        assert r_browser.headers.get("access-control-allow-origin") == "https://emby.myhome.example"
        assert r_mixed.status_code == 200
        assert r_mixed.headers.get("x-cloudautostrm-proxy") == "single-hop-proxy:https-mixed-content"
        # 非 HEAD 劫持命中已触发下一集预热并透传 client_ip
        assert len(prewarm_seen) >= 2
        assert prewarm_seen[0]["drive_key"] == "115"
        assert prewarm_seen[0]["client_ip"] == "172.17.0.1"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t_http.join(timeout=2.0)

    # 5) 验证 Starlette WebSocketRoute 双工透明转发
    import websockets

    ws_port = _pick_free_port()
    ws_ready = threading.Event()
    ws_stop_holder: dict[str, Any] = {}

    def _run_ws_echo():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _handler(websocket):
            async for msg in websocket:
                if isinstance(msg, bytes):
                    await websocket.send(b"echo:" + msg)
                else:
                    await websocket.send(f"echo:{msg}")

        async def _main():
            stop_fut = loop.create_future()
            ws_stop_holder["loop"] = loop
            ws_stop_holder["stop_fut"] = stop_fut
            async with websockets.serve(_handler, "127.0.0.1", ws_port):
                ws_ready.set()
                await stop_fut

        loop.run_until_complete(_main())
        loop.close()

    t_ws = threading.Thread(target=_run_ws_echo, daemon=True)
    t_ws.start()
    assert ws_ready.wait(timeout=3.0)
    try:
        ws_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {"target_url": f"http://127.0.0.1:{ws_port}", "type": "emby"},
            networks=[],
        )
        with TestClient(ws_app) as tc:
            with tc.websocket_connect("/embywebsocket?api_key=tok1") as ws:
                ws.send_text("hello-emby")
                assert ws.receive_text() == "echo:hello-emby"
                ws.send_bytes(b"\x01\x02")
                assert ws.receive_bytes() == b"echo:\x01\x02"
    finally:
        loop = ws_stop_holder.get("loop")
        fut = ws_stop_holder.get("stop_fut")
        if loop and fut and not fut.done():
            loop.call_soon_threadsafe(fut.set_result, None)
        t_ws.join(timeout=2.0)


def test_stage2_playback_accel_3tier_stream_proxy_head_cache_prewarm_and_nginx(tmp_path: Path, monkeypatch):
    """覆盖 2.3：playback_accel (drive_key, fid, size) 防串片 + 原子写 + 接入 dl2_stream_proxy 三级缓存与 CORS Expose、
    probe_redirect_head_meta 进程缓存、prewarm 探针屏蔽/ua_bucket/2MiB 预取、Nginx 头缓冲与 403 双栈诊断指引。"""
    cache_dir = tmp_path / "head_cache"
    cache_dir.mkdir(parents=True)
    monkeypatch.setattr(playback_accel, "head_cache_dir", lambda: cache_dir)
    playback_accel.clear_head_cache()
    dl2_stream_proxy.range_block_cache.clear()
    dl2_primitives.clear_head_meta_cache()

    # 1) (drive_key, fid, size) 绑定键防同名不同盘/不同体积串片，且无残留临时文件
    data_a = b"A" * 4096
    data_b = b"B" * 4096
    playback_accel.put_head_chunk("movie/demo.mkv", data_a, drive_key="quark", fid="fid_1", file_size=100_000)
    playback_accel.put_head_chunk("movie/demo.mkv", data_b, drive_key="uc", fid="fid_1", file_size=100_000)
    assert playback_accel.get_head_chunk_slice("movie/demo.mkv", 0, 15, drive_key="quark", fid="fid_1", file_size=100_000) == b"A" * 16
    assert playback_accel.get_head_chunk_slice("movie/demo.mkv", 0, 15, drive_key="uc", fid="fid_1", file_size=100_000) == b"B" * 16
    assert playback_accel.get_head_chunk_slice("movie/demo.mkv", 0, 15, drive_key="quark", fid="fid_1", file_size=200_000) is None
    assert list(cache_dir.glob(".strmtmp.*")) == []

    # 2) dl2_stream_proxy Tier 2 磁盘片头命中：零上游网络请求 + Access-Control-Expose-Headers
    fake_req = SimpleNamespace(headers={"range": "bytes=0-1023"})
    resp_disk = asyncio.run(
        dl2_stream_proxy.proxy_stream_response(
            fake_req,  # type: ignore[arg-type]
            drive_key="quark",
            clean_path="movie/demo.mkv",
            fid="fid_1",
            upstream_url="https://should-never-connect.invalid/file.mkv",
            upstream_headers=(),
            extra_headers={"X-Test": "1"},
            is_head=False,
            file_size=100_000,
        )
    )
    assert resp_disk.status_code == 206
    assert resp_disk.body == b"A" * 1024
    assert resp_disk.headers.get("x-dl2-range-cache") == "disk-head-hit"
    assert resp_disk.headers.get("content-range") == "bytes 0-1023/100000"
    assert resp_disk.headers.get("access-control-expose-headers") == "Content-Length, Content-Range, Accept-Ranges"

    # 3) probe_redirect_head_meta 进程有界缓存：同 (drive_key, fid) 第二次零上游 HTTP 调用
    probe_calls = {"n": 0}

    class _FakeResp:
        status_code = 206
        headers = {"Content-Range": "bytes 0-0/987654321", "Content-Type": "video/x-matroska"}

        def close(self):
            return None

    def _fake_hop_get(url, **kw):
        probe_calls["n"] += 1
        return _FakeResp()

    monkeypatch.setattr(dl2_redirect._HOP_SESSION, "get", _fake_hop_get)
    monkeypatch.setattr("app.core.net_safety.validate_outbound_url", lambda *a, **kw: None)
    s1, ct1 = dl2_primitives.probe_redirect_head_meta(
        "https://cdn.example/video.mkv",
        cached_size=0,
        clean_path="tv/ep1.mkv",
        drive_key="189",
        fid="fid_head_1",
    )
    s2, ct2 = dl2_primitives.probe_redirect_head_meta(
        "https://cdn.example/video.mkv",
        cached_size=0,
        clean_path="tv/ep1.mkv",
        drive_key="189",
        fid="fid_head_1",
    )
    assert (s1, ct1) == (987654321, "video/x-matroska")
    assert (s2, ct2) == (987654321, "video/x-matroska")
    assert probe_calls["n"] == 1

    # 4) prewarm.schedule_next_episode_prewarm：屏蔽扫描探针 UA + ua_bucket 分桶去重 + 透传 strict_account_id/client_ip + 夸克 2MiB 片头预取
    dl2_prewarm._NEXT_EP_RECENT.clear()
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        with SessionCls() as db:
            acc = DriveAccount(name="quark_main", drive_type="quark", enabled=True, cookie="k=v")
            db.add(acc)
            db.flush()
            acc_id = int(acc.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc_id,
                        full_path="/剧集/测试剧/S01E01.mkv",
                        fid="f1",
                        name="S01E01.mkv",
                        is_dir=False,
                        size=10240,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_id,
                        full_path="/剧集/测试剧/S01E02.mkv",
                        fid="f2",
                        name="S01E02.mkv",
                        is_dir=False,
                        size=20480,
                    ),
                ]
            )
            db.commit()

        # 扫描探针 UA 必须直接屏蔽返回 False
        assert (
            dl2_prewarm.schedule_next_episode_prewarm(
                drive_key="quark",
                clean_path="剧集/测试剧/S01E01.mkv",
                account_id=acc_id,
                user_agent="Lavf/60.16.100",
                client_ip="192.168.9.20",
                force_in_testing=True,
            )
            is False
        )

        # 同步拦截 background_job_manager.submit_ephemeral 立即执行 worker，验证透传与 2MiB 片头预取
        resolved_calls: list[dict[str, Any]] = []
        monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)
        monkeypatch.setattr("app.db.session.engine", engine)
        monkeypatch.setattr(
            "app.services.background_jobs.background_job_manager.submit_ephemeral",
            lambda fn, name="": fn(),
        )

        def _fake_next_resolve(bind, dk, nxt_p, **kw):
            resolved_calls.append({"drive_key": dk, "path": nxt_p, **kw})
            return (
                SimpleNamespace(
                    mode="proxy",
                    url="https://quark-cdn.example/s01e02.mkv",
                    fid="f2",
                    size=20480,
                    upstream_headers=(("Cookie", "k=v"),),
                ),
                "prewarm",
                1.0,
                0.0,
            )

        class _FakeHeadResp:
            status_code = 206
            headers = {"Content-Range": "bytes 0-20479/20480"}

            def iter_content(self, chunk_size=131072):
                yield b"Q" * 20480

            def close(self):
                return None

        monkeypatch.setattr(dl2_redirect, "resolve_for_redirect_in_fresh_session", _fake_next_resolve)
        monkeypatch.setattr(dl2_prewarm.requests.Session, "get", lambda self, *a, **kw: _FakeHeadResp())

        ok_ua1 = dl2_prewarm.schedule_next_episode_prewarm(
            drive_key="quark",
            clean_path="剧集/测试剧/S01E01.mkv",
            account_id=acc_id,
            user_agent="Infuse/7.7",
            client_ip="223.104.1.10",
            force_in_testing=True,
        )
        # 同 UA 120s 内去重
        dup_ua1 = dl2_prewarm.schedule_next_episode_prewarm(
            drive_key="quark",
            clean_path="剧集/测试剧/S01E01.mkv",
            account_id=acc_id,
            user_agent="Infuse/7.7",
            client_ip="223.104.1.10",
            force_in_testing=True,
        )
        # 不同 UA 分桶独立触发
        ok_ua2 = dl2_prewarm.schedule_next_episode_prewarm(
            drive_key="quark",
            clean_path="剧集/测试剧/S01E01.mkv",
            account_id=acc_id,
            user_agent="VidHub/1.6",
            client_ip="223.104.1.11",
            force_in_testing=True,
        )
        assert ok_ua1 is True
        assert dup_ua1 is False
        assert ok_ua2 is True
        assert len(resolved_calls) == 2
        assert resolved_calls[0]["strict_account_id"] == acc_id
        assert resolved_calls[0]["client_ip"] == "223.104.1.10"
        assert resolved_calls[0]["path"] == "剧集/测试剧/S01E02.mkv"
        # 2 MiB 片头预取已落盘至 playback_accel
        assert playback_accel.get_head_chunk_slice("剧集/测试剧/S01E02.mkv", 0, 31, drive_key="quark", fid="f2", file_size=20480) == b"Q" * 32
        # 6) 验证 302 探针 115 / 夸克 403 诊断提示包含 IPv4/IPv6 双栈出口不一致指引
        with SessionCls() as db:
            hints_115 = dl2_playback_probe.collect_playback_diagnostics_hints(
                db,
                probe_result={
                    "stage1_input": {"drive": "115"},
                    "stage3_resolve": {},
                    "stage4_upstream": {"ok": False, "http_status": 403},
                },
                stats_snapshot={},
            )
            assert any("IPv4/IPv6" in str(h.get("detail") or "") for h in hints_115)
            hints_quark = dl2_playback_probe.collect_playback_diagnostics_hints(
                db,
                probe_result={
                    "stage1_input": {"drive": "quark"},
                    "stage3_resolve": {},
                    "stage4_upstream": {"ok": False, "http_status": 403},
                },
                stats_snapshot={},
            )
            assert any("IPv4/IPv6" in str(h.get("detail") or "") for h in hints_quark)
    finally:
        engine.dispose()

    # 5) 验证 Nginx fork-full/default /dl2/ 与 /dav/ 补齐 proxy_buffer_size 32k; proxy_buffers 4 32k; 且保留 keepalive
    nginx_conf = (Path(__file__).resolve().parents[2] / "default").read_text(encoding="utf-8")
    assert nginx_conf.count("proxy_buffer_size 32k;") >= 3
    assert nginx_conf.count("proxy_buffers 4 32k;") >= 3
    assert "keepalive " in nginx_conf
