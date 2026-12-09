"""v2.60.3 Batch 1 隔离库回归测试：
1. MediaInfo 预探测两阶段检索（Phase 1 最近入库 + Phase 2 净片名回退，严格仅按 Item.Name 过滤 SearchTerm）
   + strm_path_map 反向映射 + 非管理员 403 回退 /Users/Me + .strm 新于侧车原地洗版刷新
2. PlaybackInfo 连续失败熔断（禁伪绿）+ PostIngestPipeline Stage 7 独立命名空间解耦
   + media_post/pipeline.py 延迟预探测至 REFRESH 后 + 多集目录孤儿 .strm 连带清理同 stem 侧车
   + sync_mediainfo_from_emby 兼容 Jellyfin 与 POST /api/library-health/sync-mediainfo 短会话
3. Tier-2 磁盘片头缓存全形态前缀续传（无 Range / bytes=0- / 有界 bytes=0-4194303 + 续传 403 刷新重试）
   + 锁内二次核验防 2MiB 降级 8MiB + clear_head_cache 保留 <60s 活跃 .strmtmp
4. 双进程 stream-cache/clear（Tier-1 + Tier-2 + 审计日志 + 不可达降级）
   + stream-cache-stats 不可达不伪造 0 且外网探测期间 0 活跃 DB 连接
"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core import deps as core_deps
from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.security import create_access_token
from app.db import runtime as db_runtime, session as db_session
from app.db.base import Base
from app.main import app
from app.models.audit_log import AuditLog
from app.models.media_post import ExternalMediaTarget
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.services import (
    dl2_stream_proxy,
    dl302_strm,
    mediainfo_sync,
    playback_accel,
    playback_sync,
)
from app.services.background_jobs import BackgroundJobManager
from app.services.media_post import pipeline as media_post_pipeline
from app.services.post_ingest_pipeline import PostIngestPipeline, PostIngestRequest


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_isolated_db(tmp_path: Path, name: str):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


def _seed_users(SessionCls):
    with SessionCls() as db:
        def _perm(code: str) -> Permission:
            p = db.query(Permission).filter(Permission.code == code).first()
            if p is None:
                p = Permission(code=code, name=code)
                db.add(p)
                db.flush()
            return p

        p_read = _perm(TASK_READ)
        p_write = _perm(TASK_WRITE)

        r_ro = Role(name="b1_ro", description="ro")
        r_ro.permissions.append(p_read)
        r_rw = Role(name="b1_rw", description="rw")
        r_rw.permissions.extend([p_read, p_write])
        db.add_all([r_ro, r_rw])
        db.flush()

        u_ro = User(username="b1_reader", email="b1_reader@local.test", hashed_password="x", is_active=True)
        u_ro.roles.append(r_ro)
        u_rw = User(username="b1_admin", email="b1_admin@local.test", hashed_password="x", is_active=True)
        u_rw.roles.append(r_rw)
        db.add_all([u_ro, u_rw])
        db.commit()
        db.refresh(u_ro)
        db.refresh(u_rw)
        return (
            create_access_token(str(u_ro.id), [TASK_READ]),
            create_access_token(str(u_rw.id), [TASK_READ, TASK_WRITE]),
        )


# =====================================================================
# 1. MediaInfo 两阶段命中 + strm_path_map + 非管理员 403 回退 + 洗版刷新
# =====================================================================


def test_mediainfo_preprobe_two_phase_strict_name_search_and_non_admin_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mock Emby/Jellyfin 严格仅按 Item.Name 匹配 SearchTerm（复现真实服务端行为）：
    - 阶段 1 DateCreated DESC 命中新入库剧集（Name="第 1 集"）
    - 阶段 2 净片名回退命中老电影（Name="流浪地球2"）与老剧集（Series="三体" -> ParentId Episode）
    - strm_path_map 反向映射命中子目录挂载
    - VirtualFolders 403 + /Users 403 自动回退 /Users/Me
    - .strm mtime > sidecar.mtime 触发原地洗版侧车刷新
    """
    engine, SessionCls = _make_isolated_db(tmp_path, "b1_mi_two_phase.db")
    strm_root = tmp_path / "strm"

    ep_recent = strm_root / "剧集" / "庆余年 (2019)" / "Season 01" / "S01E01.strm"
    mv_old = strm_root / "电影" / "流浪地球2 (2023)" / "流浪地球2 (2023) - 2160p.strm"
    ep_old = strm_root / "剧集" / "三体 (2023)" / "第1季" / "三体.S01E02.strm"
    ep_mapped = strm_root / "映射剧集" / "狂飙" / "第1季" / "S01E01.strm"
    for p in (ep_recent, mv_old, ep_old, ep_mapped):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("http://127.0.0.1:8000/dl2/mock\n", encoding="utf-8")

    # 预先给 ep_recent 写一份“更旧”的完整侧车，验证 .strm mtime > sidecar.mtime 时仍会刷新
    stale_sidecar = ep_recent.with_name("S01E01-mediainfo.json")
    stale_sidecar.write_text(
        json.dumps({"MediaSources": [{"Bitrate": 1000, "MediaStreams": [{"Type": "Video", "Width": 1280}]}]}),
        encoding="utf-8",
    )
    old_ts = time.time() - 3600
    os.utime(stale_sidecar, (old_ts, old_ts))
    os.utime(ep_recent, (old_ts + 600, old_ts + 600))

    observed: dict[str, Any] = {"queries": [], "probed_ids": [], "me_called": False}

    # 严格模拟 Emby/Jellyfin 服务端数据：仅 ep_recent 和 ep_mapped 在“最近入库”列表里；mv_old 和 ep_old 是老片
    recent_items = [
        {
            "Id": "id-qy-1",
            "Name": "第 1 集",
            "Type": "Episode",
            "Path": "/media/剧集/庆余年 (2019)/Season 01/S01E01.strm",
            "MediaSources": [],
        },
        {
            "Id": "id-kb-1",
            "Name": "第 1 集",
            "Type": "Episode",
            "Path": "/emby_mapped_tv/狂飙/第1季/S01E01.strm",
            "MediaSources": [],
        },
    ]
    all_movies = [
        {
            "Id": "id-we2",
            "Name": "流浪地球2",
            "Type": "Movie",
            "Path": "/media/电影/流浪地球2 (2023)/流浪地球2 (2023) - 2160p.strm",
            "MediaSources": [],
        }
    ]
    all_series = [
        {
            "Id": "series-st",
            "Name": "三体",
            "Type": "Series",
            "Path": "/media/剧集/三体 (2023)",
        }
    ]
    episodes_by_series = {
        "series-st": [
            {
                "Id": "id-st-2",
                "Name": "第 2 集",
                "Type": "Episode",
                "Path": "/media/剧集/三体 (2023)/第1季/三体.S01E02.strm",
                "MediaSources": [],
            }
        ]
    }

    class _StrictEmbyHandler(BaseHTTPRequestHandler):
        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/emby/"):
                self.send_response(404)
                self.end_headers()
                return
            sp = urlsplit(self.path)
            qs = parse_qs(sp.query)
            observed["queries"].append((sp.path, qs))

            # 非管理员 Token：VirtualFolders 与 /Users 均返回 403
            if sp.path == "/Library/VirtualFolders":
                self._send_json({"error": "forbidden"}, status=403)
                return
            if sp.path == "/Users":
                self._send_json({"error": "forbidden"}, status=403)
                return
            if sp.path == "/Users/Me":
                observed["me_called"] = True
                self._send_json({"Id": "non-admin-42", "Name": "family"})
                return

            if sp.path == "/Users/non-admin-42/Items":
                search_term = (qs.get("SearchTerm") or [""])[0].strip()
                types = set((qs.get("IncludeItemTypes") or [""])[0].split(","))
                parent_id = (qs.get("ParentId") or [""])[0].strip()

                if not search_term and not parent_id:
                    # 阶段 1：最近入库（不含老片 mv_old / ep_old）
                    self._send_json({"Items": recent_items})
                    return

                if parent_id and "Episode" in types:
                    self._send_json({"Items": episodes_by_series.get(parent_id, [])})
                    return

                # 严格按 Item.Name 匹配 SearchTerm（绝不匹配 Path！）
                candidates: list[dict[str, Any]] = []
                if "Movie" in types:
                    candidates.extend(all_movies)
                if "Series" in types:
                    candidates.extend(all_series)
                if "Episode" in types:
                    candidates.extend(recent_items)
                    for eps in episodes_by_series.values():
                        candidates.extend(eps)
                matched = [it for it in candidates if search_term.lower() in str(it.get("Name", "")).lower()]
                self._send_json({"Items": matched})
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            if self.path.startswith("/emby/"):
                self.send_response(404)
                self.end_headers()
                return
            sp = urlsplit(self.path)
            if sp.path.startswith("/Items/") and sp.path.endswith("/PlaybackInfo"):
                item_id = sp.path.split("/")[2]
                observed["probed_ids"].append(item_id)
                self._send_json(
                    {
                        "MediaSources": [
                            {
                                "Container": "mkv",
                                "Size": 4_000_000_000,
                                "Bitrate": 16_000_000,
                                "RunTimeTicks": 30_000_000_000,
                                "MediaStreams": [
                                    {"Type": "Video", "Codec": "hevc", "Width": 3840, "Height": 2160},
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
    httpd = HTTPServer(("127.0.0.1", port), _StrictEmbyHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(mediainfo_sync, "validate_outbound_url", lambda _u: None)
    try:
        with SessionCls() as db:
            db.add(
                ExternalMediaTarget(
                    name="jf-non-admin",
                    kind="jellyfin",
                    url=f"http://127.0.0.1:{port}",
                    token="tok-non-admin",
                    path_prefix="/media",
                    extra_config_json=json.dumps({"strm_path_map": {"/映射剧集": "/emby_mapped_tv"}}),
                    enabled=True,
                )
            )
            db.commit()

            res = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=[
                    "剧集/庆余年 (2019)/Season 01/S01E01.strm",
                    "电影/流浪地球2 (2023)/流浪地球2 (2023) - 2160p.strm",
                    "剧集/三体 (2023)/第1季/三体.S01E02.strm",
                    "映射剧集/狂飙/第1季/S01E01.strm",
                ],
                strm_root_dir=str(strm_root),
                config_override={
                    "mediainfo_preprobe_enabled": True,
                    "write_sidecar_json": True,
                    "max_batch_items": 10,
                    "delay_seconds": 0.0,
                },
                skip_delay=True,
                skip_sleep=True,
            )

        assert res["ok"] is True
        assert observed["me_called"] is True
        assert set(observed["probed_ids"]) == {"id-qy-1", "id-we2", "id-st-2", "id-kb-1"}
        assert res["probed"] == 4
        assert res["probed_success"] == 4
        assert res["sidecars_written"] == 4

        # 验证 ep_recent 的旧侧车已因 .strm mtime 更新而被刷新为 3840x2160
        refreshed = json.loads(stale_sidecar.read_text(encoding="utf-8"))
        assert refreshed["MediaSources"][0]["Bitrate"] == 16_000_000
        assert mv_old.with_name("流浪地球2 (2023) - 2160p-mediainfo.json").is_file()
        assert ep_old.with_name("三体.S01E02-mediainfo.json").is_file()
        assert ep_mapped.with_name("S01E01-mediainfo.json").is_file()
    finally:
        httpd.shutdown()
        httpd.server_close()
        engine.dispose()


# =====================================================================
# 2. 熔断防伪绿 + Stage 7 独立槽解耦 + media_post 顺序 + 孤儿侧车清理 + Jellyfin 手动补齐
# =====================================================================


def test_mediainfo_circuit_breaker_pipeline_decoupling_and_orphan_sidecar_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, SessionCls = _make_isolated_db(tmp_path, "b1_cb_and_pipe.db")
    strm_root = tmp_path / "strm"
    paths = []
    for i in range(1, 5):
        p = strm_root / "剧集" / "熔断剧" / "Season 01" / f"S01E0{i}.strm"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("http://127.0.0.1:8000/dl2/x\n", encoding="utf-8")
        paths.append(f"剧集/熔断剧/Season 01/S01E0{i}.strm")

    try:
        # 2a) 连续 2 次 PlaybackInfo 超时 -> 立刻熔断，不继续打第 3/4 条，且 ok=False
        probe_calls = 0

        class _MockResp:
            def __init__(self, data: Any, status_code: int = 200):
                self._data = data
                self.status_code = status_code
                self.text = "ok"

            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                return self._data

        def _fake_req(method, base_url, sub_path, *, token, params=None, json_body=None, timeout=None):
            nonlocal probe_calls
            if sub_path == "/Users":
                return _MockResp([{"Id": "u-admin", "Policy": {"IsAdministrator": True}}])
            if sub_path.endswith("/Items"):
                return _MockResp(
                    {
                        "Items": [
                            {"Id": f"cb-{i}", "Path": f"/media/剧集/熔断剧/Season 01/S01E0{i}.strm", "MediaSources": []}
                            for i in range(1, 5)
                        ]
                    }
                )
            if "/PlaybackInfo" in sub_path:
                probe_calls += 1
                raise TimeoutError("emby probe read timed out")
            return _MockResp([])

        monkeypatch.setattr(mediainfo_sync, "validate_outbound_url", lambda _u: None)
        monkeypatch.setattr(mediainfo_sync, "_emby_or_jellyfin_libraries", lambda *_a, **_kw: [{"locations": ["/media"]}])
        monkeypatch.setattr(mediainfo_sync, "_emby_or_jellyfin_request", _fake_req)
        with SessionCls() as db:
            db.add(
                ExternalMediaTarget(
                    name="emby-cb",
                    kind="emby",
                    url="http://127.0.0.1:8096",
                    token="k",
                    enabled=True,
                )
            )
            db.commit()
            res_cb = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=paths,
                strm_root_dir=str(strm_root),
                config_override={"delay_seconds": 0.0, "max_batch_items": 10},
                skip_delay=True,
                skip_sleep=True,
            )

        assert probe_calls == 2, f"expected circuit breaker after 2 timeouts, got {probe_calls}"
        assert res_cb["ok"] is False
        assert res_cb["targets"][0]["ok"] is False
        assert res_cb["targets"][0]["probed_success"] == 0

        # 2b) PostIngestPipeline 异步模式下 Stage 7 独立命名空间 mediainfo_preprobe 不阻塞下一批 post_ingest
        preprobe_started = threading.Event()
        preprobe_release = threading.Event()
        second_batch_done = threading.Event()

        def _slow_preprobe(db, **kwargs):
            preprobe_started.set()
            preprobe_release.wait(timeout=5.0)
            return {"ok": True, "probed": 1, "probed_success": 1, "sidecars_written": 0}

        monkeypatch.setattr(mediainfo_sync, "preprobe_recent_strm_items", _slow_preprobe)
        from app.services import background_jobs as bg_mod
        from app.services.dl302_strm_parts import media_refresh as strm_media_refresh

        mgr = BackgroundJobManager(max_workers=4)
        monkeypatch.setattr(bg_mod, "background_job_manager", mgr)
        monkeypatch.setattr(
            strm_media_refresh,
            "refresh_media_for_strm_dirty_dirs",
            lambda db, **kw: (second_batch_done.set(), {"ok": True, "total": 1, "succeeded": 1})[1],
        )
        monkeypatch.setattr(db_session, "SessionLocal", SessionCls)
        monkeypatch.setattr(db_runtime, "SessionLocal", SessionCls)

        pipe = PostIngestPipeline()
        try:
            pipe.enqueue(
                PostIngestRequest(
                    account_id=1,
                    trigger="batch-1",
                    want_strm=False,
                    want_sidecar=False,
                    want_nfo=False,
                    want_media_refresh=False,
                    want_cas=False,
                    want_prewarm=False,
                    want_mediainfo_preprobe=True,
                    changed_strm_paths=["剧集/A/S01E01.strm"],
                    root_dir=str(strm_root),
                    debounce_seconds=0.05,
                )
            )
            assert preprobe_started.wait(timeout=3.0), "Stage 7 mediainfo_preprobe did not start asynchronously"
            # 当 batch-1 的 Stage 7 仍阻塞在 mediainfo_preprobe 槽时，batch-2 必须能立刻跑完 post_ingest
            pipe.enqueue(
                PostIngestRequest(
                    account_id=2,
                    trigger="batch-2",
                    want_strm=False,
                    want_sidecar=False,
                    want_nfo=False,
                    want_media_refresh=True,
                    want_cas=False,
                    want_prewarm=False,
                    want_mediainfo_preprobe=False,
                    changed_dirs=["剧集/B"],
                    debounce_seconds=0.05,
                )
            )
            assert second_batch_done.wait(timeout=3.0), "post_ingest slot was blocked by slow mediainfo_preprobe!"
        finally:
            preprobe_release.set()
            pipe.shutdown(wait_seconds=3.0)
            mgr.shutdown(wait_seconds=3.0)

        # 2c) media_post/pipeline.py 含 REFRESH 时 Step 1 仅抑制 mediainfo_preprobe，Step 3 刷新后再入队
        from types import SimpleNamespace

        enqueued_reqs: list[PostIngestRequest] = []
        hook_flags_during_strm: dict[str, bool] = {}

        def _fake_gen_strm(db, log=None, **kwargs):
            st = getattr(dl302_strm._POST_HOOK_SUPPRESS_TLS, "state", None) or {}
            hook_flags_during_strm["skip_refresh"] = bool(st.get("skip_refresh"))
            hook_flags_during_strm["skip_mediainfo_preprobe"] = bool(st.get("skip_mediainfo_preprobe"))
            hook_flags_during_strm["skip_nfo"] = bool(st.get("skip_nfo"))
            hook_flags_during_strm["skip_all"] = bool(st.get("skip_all"))
            return {
                "ok": True,
                "files": 1,
                "changed_strm_paths": ["剧集/新剧/Season 01/S01E01.strm"],
                "strm_root_dir": str(strm_root),
            }

        monkeypatch.setattr(media_post_pipeline.strm_module, "generate_strm", _fake_gen_strm)
        monkeypatch.setattr(
            media_post_pipeline.refresh_module,
            "refresh_all_enabled",
            lambda db, **kw: {"ok": True, "success": 1, "failed": 0},
        )
        from app.services import post_ingest_pipeline as pip_mod

        monkeypatch.setattr(pip_mod.post_ingest_pipeline, "enqueue", lambda req: enqueued_reqs.append(req))
        fake_task = SimpleNamespace(
            id=1,
            name="post-test",
            target_root="/剧集",
            post_actions_json=json.dumps(["strm", "refresh"]),
        )
        fake_items = [
            SimpleNamespace(
                status="applied",
                dest_path="/剧集/新剧/Season 01/S01E01.mkv",
                source_path="/inbox/S01E01.mkv",
                size=1024,
            )
        ]
        with SessionCls() as db:
            res_mp = media_post_pipeline.run_post_actions(
                db,
                task=fake_task,
                run=None,
                items=fake_items,
                log=[],
            )
        assert res_mp["ok"] is True
        assert hook_flags_during_strm == {
            "skip_refresh": True,
            "skip_mediainfo_preprobe": True,
            "skip_nfo": False,
            "skip_all": False,
        }
        assert len(enqueued_reqs) == 1
        assert enqueued_reqs[0].want_mediainfo_preprobe is True
        assert enqueued_reqs[0].want_strm is False
        assert enqueued_reqs[0].want_media_refresh is False
        assert enqueued_reqs[0].changed_strm_paths == ["剧集/新剧/Season 01/S01E01.strm"]

        # 2d) 多集目录孤儿 .strm 清理连带同 stem 的 -mediainfo.json 与 .nfo 移入 .trash/，保留兄弟集
        ep_dir = strm_root / "剧集" / "多集剧" / "Season 01"
        ep_dir.mkdir(parents=True, exist_ok=True)
        keep_strm = ep_dir / "Show.S01E01.strm"
        keep_mi = ep_dir / "Show.S01E01-mediainfo.json"
        keep_nfo = ep_dir / "Show.S01E01.nfo"
        drop_strm = ep_dir / "Show.S01E02.strm"
        drop_mi = ep_dir / "Show.S01E02-mediainfo.json"
        drop_nfo = ep_dir / "Show.S01E02.nfo"
        for f, txt in (
            (keep_strm, "http://127.0.0.1:8000/dl2/keep\n"),
            (keep_mi, '{"ok":1}'),
            (keep_nfo, "<episodedetails/>"),
            (drop_strm, "http://127.0.0.1:8000/dl2/drop\n"),
            (drop_mi, '{"ok":2}'),
            (drop_nfo, "<episodedetails/>"),
        ):
            f.write_text(txt, encoding="utf-8")

        manifest_file = strm_root / f"{dl302_strm._MANIFEST_PREFIX}auto.json"
        manifest_file.write_text(
            json.dumps(
                [
                    "剧集/多集剧/Season 01/Show.S01E01.strm",
                    "剧集/多集剧/Season 01/Show.S01E02.strm",
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        from app.core import net_safety as net_safety_mod

        monkeypatch.setattr(net_safety_mod, "validate_strm_root_path", lambda p: Path(p).resolve())
        monkeypatch.setattr(
            dl302_strm,
            "load_effective_strm_config",
            lambda _db: {
                "strm_enabled": True,
                "strm_mode": "auto",
                "strm_root_dir": str(strm_root),
                "strm_prefix_url": "http://127.0.0.1:8000/dl2",
            },
        )
        monkeypatch.setattr(dl302_strm, "_inspect_reconcile_unsafe_accounts", lambda _db, _cfg: [])
        monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda _db: [])
        monkeypatch.setattr(
            dl302_strm,
            "build_auto_strm_tree",
            lambda _db, _accs, _prefix, _cfg: (
                {"剧集/多集剧/Season 01/Show.S01E01.strm": "http://127.0.0.1:8000/dl2/keep"},
                {},
            ),
        )
        with SessionCls() as db:
            reconcile_rep = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="test_b1")
        assert reconcile_rep["ok"] is True
        assert reconcile_rep["trashed_count"] == 1
        assert reconcile_rep["trashed_sidecars"] == 2
        assert keep_strm.exists() and keep_mi.exists() and keep_nfo.exists()
        assert not drop_strm.exists()
        assert not drop_mi.exists()
        assert not drop_nfo.exists()
        trash_names = {p.name for p in (strm_root / ".trash").rglob("*") if p.is_file()}
        assert {"Show.S01E02.strm", "Show.S01E02-mediainfo.json", "Show.S01E02.nfo"}.issubset(trash_names)
    finally:
        engine.dispose()


def test_sync_mediainfo_manual_route_supports_jellyfin_and_scoped_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/library-health/sync-mediainfo 使用短会话且 sync_mediainfo_from_emby 支持 Jellyfin。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "b1_manual_jf.db")
    try:
        _, rw_token = _seed_users(SessionCls)
        with SessionCls() as db:
            db.add(
                ExternalMediaTarget(
                    name="jf-manual",
                    kind="jellyfin",
                    url="http://127.0.0.1:8096",
                    token="jf-key",
                    enabled=True,
                )
            )
            db.commit()

        class _MockResp:
            def __init__(self, data: Any):
                self._data = data
                self.status_code = 200
                self.text = "ok"

            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                return self._data

        monkeypatch.setattr(mediainfo_sync, "validate_outbound_url", lambda _u: None)
        monkeypatch.setattr(mediainfo_sync, "_emby_or_jellyfin_libraries", lambda *_a, **_kw: [{"locations": ["/media"]}])

        def _fake_req(method, base_url, sub_path, *, token, params=None, json_body=None, timeout=None):
            if sub_path == "/Users":
                return _MockResp([{"Id": "jf-u1", "Policy": {"IsAdministrator": True}}])
            if sub_path.endswith("/Items"):
                return _MockResp({"Items": []})
            return _MockResp([])

        monkeypatch.setattr(mediainfo_sync, "_emby_or_jellyfin_request", _fake_req)
        monkeypatch.setattr(core_deps, "SessionLocal", SessionCls)
        monkeypatch.setattr(db_session, "SessionLocal", SessionCls)
        monkeypatch.setattr(db_runtime, "SessionLocal", SessionCls)

        tc = TestClient(app)
        resp = tc.post(
            "/api/library-health/sync-mediainfo?limit=10",
            headers={"Authorization": f"Bearer {rw_token}"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert len(data["targets"]) == 1
        assert data["targets"][0]["name"] == "jf-manual"
        assert data["targets"][0]["kind"] == "jellyfin"
    finally:
        engine.dispose()


# =====================================================================
# 3. Tier-2 磁盘片头缓存全形态前缀续传 + 403 续传刷新 + 锁内防降级 + .strmtmp 保护
# =====================================================================


def test_tier2_disk_head_prefix_full_open_bounded_and_403_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 Tier-2 2 MiB 预热片头在 4 种客户端 Range 下真实命中并从 2 MiB 后续传上游：
    1) 无 Range（full -> 200，无 Content-Range，上游首跳 bytes=2097152-5242879）
    2) Range: bytes=0-（open -> 206，上游首跳 bytes=2097152-5242879）
    3) Range: bytes=0-4194303（<=8 MiB 有界跨 2 MiB 边界 -> 206，上游首跳 403 后触发 refresh_upstream 重试成功）
    4) Range: bytes=0-1048575（完全在 2 MiB 内 -> 206 disk-head-hit，上游 0 请求）
    """
    head_len = 2 * 1024 * 1024
    total_len = 5 * 1024 * 1024
    # 构造带位置指纹的 5 MiB 确定性测试载荷
    pattern_chunk = bytes(range(256)) * 4096  # 1 MiB
    payload = b"".join(bytes([(i * 37 + idx) % 256 for idx in range(1024 * 1024)]) for i in range(5))
    assert len(payload) == total_len
    del pattern_chunk

    cache_dir = tmp_path / "head_cache"
    monkeypatch.setattr(playback_accel, "head_cache_dir", lambda: cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    playback_accel.clear_head_cache()
    dl2_stream_proxy.range_block_cache.clear()
    monkeypatch.setattr(
        playback_accel,
        "get_cached_accel_config_fast",
        lambda: {
            "head_cache_enabled": True,
            "head_cache_mb_per_file": 8,
            "head_cache_max_total_mb": 64,
            "prefetch_chunks": 1,
            "nginx_zero_buffering": True,
        },
    )

    async def _fake_cfg_async():
        return playback_accel.get_cached_accel_config_fast()

    monkeypatch.setattr(playback_accel, "get_cached_accel_config_async", _fake_cfg_async)

    drive_key = "quark:acc1"
    fid = "fid-tier2-prefix-1"
    subpath = "movies/demo.mkv"
    playback_accel.put_head_chunk(
        subpath,
        payload[:head_len],
        max_total_mb=64,
        drive_key=drive_key,
        fid=fid,
        file_size=total_len,
    )

    seen_ranges: list[str] = []
    fail_once_token = {"should_403": False, "refreshed": 0}

    class _RangeUpstreamHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            rng = self.headers.get("Range") or ""
            seen_ranges.append(f"{self.path}|{rng}")
            if fail_once_token["should_403"] and "expired=1" in self.path:
                fail_once_token["should_403"] = False
                self.send_response(403)
                self.send_header("Content-Length", "9")
                self.end_headers()
                self.wfile.write(b"forbidden")
                return
            if rng.startswith("bytes="):
                spec = rng[6:].split(",", 1)[0].strip()
                s_str, _, e_str = spec.partition("-")
                start = int(s_str)
                end = int(e_str) if e_str else (total_len - 1)
                body = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total_len}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Length", str(total_len))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    port = _pick_free_port()
    httpd = HTTPServer(("127.0.0.1", port), _RangeUpstreamHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(dl2_stream_proxy, "validate_outbound_url", lambda *_a, **_kw: None)

    from starlette.requests import Request as StarletteRequest

    def _make_req(range_header: str | None) -> StarletteRequest:
        raw_headers = []
        if range_header:
            raw_headers.append((b"range", range_header.encode("latin-1")))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": f"/dl2/{subpath}",
            "raw_path": f"/dl2/{subpath}".encode("utf-8"),
            "query_string": b"",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8001),
        }
        return StarletteRequest(scope)

    async def _call_and_consume(
        *,
        url: str,
        range_header: str | None,
        refresh_upstream=None,
    ):
        resp = await dl2_stream_proxy.proxy_stream_response(
            _make_req(range_header),
            drive_key=drive_key,
            clean_path=subpath,
            fid=fid,
            upstream_url=url,
            upstream_headers=(),
            extra_headers={},
            is_head=False,
            file_size=total_len,
            refresh_upstream=refresh_upstream,
        )
        if hasattr(resp, "body_iterator"):
            chunks = []
            async for ch in resp.body_iterator:
                chunks.append(bytes(ch))
            return resp, b"".join(chunks)
        return resp, bytes(resp.body)

    try:
        base_url = f"http://127.0.0.1:{port}/stream.mkv"

        # 3a) 无 Range（full -> 200，无 Content-Range，上游仅从 2 MiB 开始拉）
        seen_ranges.clear()
        resp_full, body_full = asyncio.run(_call_and_consume(url=base_url, range_header=None))
        assert resp_full.status_code == 200
        assert "content-range" not in {k.lower() for k in resp_full.headers.keys()}
        assert resp_full.headers.get("X-DL2-Range-Cache") == "disk-head-prefix"
        assert body_full == payload
        assert seen_ranges == [f"/stream.mkv|bytes={head_len}-{total_len - 1}"]

        # 重新放回 2 MiB 片头（避免前面 3a 异步升级成 5 MiB 影响 3b/3c 验证）
        playback_accel.clear_head_cache()
        dl2_stream_proxy.range_block_cache.clear()
        playback_accel.put_head_chunk(
            subpath, payload[:head_len], max_total_mb=64, drive_key=drive_key, fid=fid, file_size=total_len
        )

        # 3b) Range: bytes=0-（open -> 206，上游仅从 2 MiB 开始拉）
        seen_ranges.clear()
        resp_open, body_open = asyncio.run(_call_and_consume(url=base_url, range_header="bytes=0-"))
        assert resp_open.status_code == 206
        assert resp_open.headers.get("Content-Range") == f"bytes 0-{total_len - 1}/{total_len}"
        assert resp_open.headers.get("X-DL2-Range-Cache") == "disk-head-prefix"
        assert body_open == payload
        assert seen_ranges == [f"/stream.mkv|bytes={head_len}-{total_len - 1}"]

        # 重新放回 2 MiB 片头
        playback_accel.clear_head_cache()
        dl2_stream_proxy.range_block_cache.clear()
        playback_accel.put_head_chunk(
            subpath, payload[:head_len], max_total_mb=64, drive_key=drive_key, fid=fid, file_size=total_len
        )

        # 3c) Range: bytes=0-4194303（有界 <=8MiB 跨 2MiB 边界 + 续传 403 触发 refresh_upstream 重试）
        seen_ranges.clear()
        fail_once_token["should_403"] = True
        fail_once_token["refreshed"] = 0

        def _refresh_cb():
            fail_once_token["refreshed"] += 1
            return (f"{base_url}?fresh=1", ())

        end_4m = 4 * 1024 * 1024 - 1
        resp_4m, body_4m = asyncio.run(
            _call_and_consume(
                url=f"{base_url}?expired=1",
                range_header=f"bytes=0-{end_4m}",
                refresh_upstream=_refresh_cb,
            )
        )
        assert resp_4m.status_code == 206
        assert resp_4m.headers.get("Content-Range") == f"bytes 0-{end_4m}/{total_len}"
        assert resp_4m.headers.get("X-DL2-Range-Cache") == "disk-head-prefix"
        assert body_4m == payload[: end_4m + 1]
        assert fail_once_token["refreshed"] == 1
        assert seen_ranges == [
            f"/stream.mkv?expired=1|bytes={head_len}-{end_4m}",
            f"/stream.mkv?fresh=1|bytes={head_len}-{end_4m}",
        ]

        # 3d) Range: bytes=0-1048575（完全在磁盘片头内 -> 0ms disk-head-hit，0 上游请求）
        seen_ranges.clear()
        resp_hit, body_hit = asyncio.run(_call_and_consume(url=base_url, range_header="bytes=0-1048575"))
        assert resp_hit.status_code == 206
        assert resp_hit.headers.get("X-DL2-Range-Cache") == "disk-head-hit"
        assert body_hit == payload[: 1024 * 1024]
        assert seen_ranges == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_playback_accel_locked_no_downgrade_and_fresh_strmtmp_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发写入 2 MiB 绝不降级已落盘的 8 MiB 片头，且 clear_head_cache 保留 <60s 的活跃 .strmtmp。"""
    cache_dir = tmp_path / "head_cache_race"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(playback_accel, "head_cache_dir", lambda: cache_dir)
    playback_accel.clear_head_cache()

    orig_write_tmp = playback_accel._write_temp_bytes_no_lock
    entered_small = threading.Event()
    proceed_small = threading.Event()

    def _hooked_write_tmp(root: Path, data: bytes) -> Path:
        tmp = orig_write_tmp(root, data)
        if len(data) == 2 * 1024 * 1024:
            entered_small.set()
            proceed_small.wait(timeout=3.0)
        return tmp

    monkeypatch.setattr(playback_accel, "_write_temp_bytes_no_lock", _hooked_write_tmp)

    def _writer_small() -> None:
        playback_accel.put_head_chunk(
            "race.mkv",
            b"S" * (2 * 1024 * 1024),
            max_total_mb=32,
            drive_key="quark:a",
            fid="race-fid",
            file_size=100 * 1024 * 1024,
        )

    t_small = threading.Thread(target=_writer_small)
    t_small.start()
    assert entered_small.wait(timeout=3.0)
    # 在 2 MiB 写完临时文件、尚未拿锁 os.replace 之际，并发写入 8 MiB 片头
    dst_big = playback_accel.put_head_chunk(
        "race.mkv",
        b"B" * (8 * 1024 * 1024),
        max_total_mb=32,
        drive_key="quark:a",
        fid="race-fid",
        file_size=100 * 1024 * 1024,
    )
    proceed_small.set()
    t_small.join(timeout=3.0)

    assert dst_big is not None and dst_big.stat().st_size == 8 * 1024 * 1024
    assert dst_big.read_bytes()[:4] == b"BBBB"

    # 验证 clear_head_cache 仅清理 >60s 的陈旧 .strmtmp，保留刚创建的活跃 .strmtmp
    fresh_tmp = cache_dir / ".strmtmp.fresh123456"
    stale_tmp = cache_dir / ".strmtmp.stale123456"
    fresh_tmp.write_bytes(b"fresh")
    stale_tmp.write_bytes(b"stale")
    old_mtime = time.time() - 180.0
    os.utime(stale_tmp, (old_mtime, old_mtime))

    cleared = playback_accel.clear_head_cache()
    assert cleared["ok"] is True
    assert not dst_big.exists()
    assert not stale_tmp.exists()
    assert fresh_tmp.exists()


# =====================================================================
# 4. 双进程 stream-cache/clear + 不可达 stats + 0 活跃 DB 连接验证
# =====================================================================


def test_stream_cache_clear_dual_process_and_stats_unreachable_zero_db_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    1) POST /api/playback/stream-cache/clear 在双进程模式经 /api/dl2/internal/sync(clear_head_cache=True)
       同时清空 Tier-1 range_block_cache + Tier-2 磁盘片头缓存并落审计日志；:8001 不可达时降级本地并带 sync_warning
    2) GET /api/playback/stream-cache-stats 在 :8001 不可达时返回 stats_source="unreachable" + 脱敏 stats_error（禁伪造 0），
       且执行外网探测期间 SQLAlchemy 活跃连接数为 0（绝不长占 DB 连接）
    """
    engine, SessionCls = _make_isolated_db(tmp_path, "b1_dual_clear_stats.db")
    cache_dir = tmp_path / "dual_head_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(playback_accel, "head_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(core_deps, "SessionLocal", SessionCls)
    monkeypatch.setattr(db_session, "SessionLocal", SessionCls)
    monkeypatch.setattr(db_runtime, "SessionLocal", SessionCls)

    active_conns = {"count": 0}

    @event.listens_for(engine, "connect")
    def _on_connect(_dbapi_conn, _conn_record):
        active_conns["count"] += 1

    @event.listens_for(engine, "close")
    def _on_close(_dbapi_conn, _conn_record):
        active_conns["count"] = max(0, active_conns["count"] - 1)

    try:
        ro_token, rw_token = _seed_users(SessionCls)
        tc = TestClient(app)

        # 4a) 写入 Tier-1 与 Tier-2 缓存，通过 /api/dl2/internal/sync(clear_head_cache=True) 验证实清
        ram_key = ("quark:a", 1, "f1", "bytes=0-1023")
        dl2_stream_proxy.range_block_cache.set(
            ram_key,
            dl2_stream_proxy._CachedRangeChunk(
                status_code=206,
                body=b"A" * 1024,
                headers={"content-type": "video/x-matroska"},
                expires_at=time.monotonic() + 120.0,
            ),
        )
        playback_accel.put_head_chunk("a.mkv", b"H" * 4096, drive_key="quark:a", fid="f1", file_size=8192)
        assert dl2_stream_proxy.range_block_cache.get(ram_key) is not None
        assert playback_accel.get_cache_stats()["files"] == 1

        r_sync = tc.post(
            "/api/dl2/internal/sync",
            json={"reason": "test_clear", "clear_head_cache": True},
        )
        assert r_sync.status_code == 200, r_sync.text
        sync_body = r_sync.json()
        assert sync_body["ok"] is True
        assert sync_body["head_cache_cleared"]["removed_files"] >= 1
        assert sync_body["head_cache_cleared"]["freed_bytes"] >= 4096
        assert sync_body["head_cache_cleared"]["ram_cleared"] >= 1
        assert dl2_stream_proxy.range_block_cache.get(ram_key) is None
        assert playback_accel.get_cache_stats()["files"] == 0

        # 4b) 双进程 POST /api/playback/stream-cache/clear 委派 :8001 并记审计日志
        monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: True)
        captured_sync_kwargs: dict[str, Any] = {}

        def _fake_notify_sync(**kwargs):
            captured_sync_kwargs.update(kwargs)
            return {
                "ok": True,
                "remote_synced": True,
                "head_cache_cleared": {"removed_files": 5, "freed_bytes": 10485760, "ram_cleared": 3},
            }

        monkeypatch.setattr(playback_sync, "notify_playback_sync", _fake_notify_sync)
        r_clear = tc.post(
            "/api/playback/stream-cache/clear",
            headers={"Authorization": f"Bearer {rw_token}"},
        )
        assert r_clear.status_code == 200, r_clear.text
        c_body = r_clear.json()
        assert captured_sync_kwargs.get("clear_head_cache") is True
        assert c_body["scope"] == "playback_process"
        assert c_body["removed_files"] == 5
        assert c_body["freed_bytes"] == 10485760
        assert c_body["ram_cleared"] == 3

        with SessionCls() as db:
            audits = list(
                db.scalars(select(AuditLog).where(AuditLog.action == "playback.stream_cache.clear")).all()
            )
            assert len(audits) == 1

        # 4c) 双进程 :8001 不可达时 clear 降级本地并附带 sync_warning
        playback_accel.put_head_chunk("b.mkv", b"X" * 2048, drive_key="quark:a", fid="f2", file_size=8192)
        monkeypatch.setattr(
            playback_sync,
            "notify_playback_sync",
            lambda **kw: {"ok": False, "remote_synced": False, "error": "connection refused"},
        )
        r_clear_fb = tc.post(
            "/api/playback/stream-cache/clear",
            headers={"Authorization": f"Bearer {rw_token}"},
        )
        assert r_clear_fb.status_code == 200
        fb_body = r_clear_fb.json()
        assert fb_body["scope"] == "local_fallback"
        assert fb_body["removed_files"] >= 1
        assert "sync_warning" in fb_body and fb_body["sync_warning"]

        # 4d) GET /api/playback/stream-cache-stats 在 :8001 不可达时返回 unreachable + 脱敏错误，且探测期间 0 活跃 DB 连接
        conns_during_http: list[int] = []

        def _fake_unreachable_stats(timeout: float = 1.5):
            conns_during_http.append(active_conns["count"])
            return {
                "source": "unreachable",
                "error": "ConnectionError: http://127.0.0.1:8001/api/dl2/internal/stats?auth_key=secret123 refused",
                "head_cache": None,
                "reverse_proxy_metrics": None,
            }

        monkeypatch.setattr(playback_sync, "fetch_playback_stats_snapshot", _fake_unreachable_stats)
        r_unreach = tc.get(
            "/api/playback/stream-cache-stats",
            headers={"Authorization": f"Bearer {ro_token}"},
        )
        assert r_unreach.status_code == 200, r_unreach.text
        u_body = r_unreach.json()
        assert u_body["stats_source"] == "unreachable"
        assert u_body["stats_error"]
        assert "secret123" not in u_body["stats_error"]
        assert conns_during_http == [0], f"expected 0 active DB connections during HTTP probe, got {conns_during_http}"
    finally:
        engine.dispose()
