"""v2.60.0 Stage 2-R2 回归测试：M-5 片头缓存双进程同步、M-7 2MiB 预取防毒、M-8/9/10/11/12 MediaInfo 预探测与 M-13 协议收口。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.errors import ApiError
from app.db.base import Base
from app.models.media_post import ExternalMediaTarget
from app.services import (
    dl2_redirect,
    dl2_stream_proxy,
    dl302_settings,
    dl302_strm,
    mediainfo_sync,
    playback_accel,
    playback_sync,
    webdav_service,
)
from app.services.dl2_redirect_parts import prewarm as dl2_prewarm
from app.services.dl2_redirect_parts import primitives as dl2_primitives
from app.services.post_ingest_pipeline import PostIngestRequest, STAGE_ORDER, post_ingest_pipeline


def _make_isolated_db(tmp_path: Path, name: str = "r2_test.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


def test_m5_playback_accel_dual_process_sync_and_lazy_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[M-5] playback_accel 跨进程失效、冷启/过期自动刷新、事件循环内保旧值不退回默认值。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "m5_accel.db")
    try:
        from contextlib import contextmanager

        @contextmanager
        def _fake_scope(auto_commit: bool = False):
            with SessionCls() as s:
                yield s
                if auto_commit:
                    s.commit()

        monkeypatch.setattr("app.db.session.session_scope", _fake_scope)
        monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)

        with SessionCls() as db:
            playback_accel.save_accel_config(db, {"head_cache_enabled": False, "head_cache_mb_per_file": 8})
            db.commit()

        # 模拟 :8001 冷启动（内存缓存为空）
        playback_accel.invalidate_accel_config_cache()
        cfg_sync = playback_accel.get_cached_accel_config_fast()
        assert cfg_sync["head_cache_enabled"] is False
        assert cfg_sync["head_cache_mb_per_file"] == 8

        # 再次清空，验证 async 入口在事件循环内通过 to_thread 读到真实配置
        playback_accel.invalidate_accel_config_cache()
        cfg_async = asyncio.run(playback_accel.get_cached_accel_config_async())
        assert cfg_async["head_cache_enabled"] is False
        assert cfg_async["head_cache_mb_per_file"] == 8

        # 模拟 30s 过期后在事件循环内调用 fast 入口：保留旧值 False（绝不退回默认值 True）
        playback_accel._CONFIG_CACHE_EXP = 0.0

        async def _check_stale_in_loop() -> dict[str, Any]:
            return playback_accel.get_cached_accel_config_fast()

        cfg_stale = asyncio.run(_check_stale_in_loop())
        assert cfg_stale["head_cache_enabled"] is False

        # PlaybackStateWatcher 独立感知 playback_accel_config 变更：仅轻失效 accel 缓存，不触发全局 dl302 重载
        watcher = playback_sync.PlaybackStateWatcher(interval_sec=5.0)
        invalidation_calls: list[dict[str, Any]] = []
        accel_invalidations = {"cnt": 0}
        monkeypatch.setattr(
            playback_sync,
            "apply_local_playback_invalidation",
            lambda **kw: invalidation_calls.append(kw) or {"ok": True},
        )
        orig_inv = playback_accel.invalidate_accel_config_cache

        def _spy_inv() -> None:
            accel_invalidations["cnt"] += 1
            orig_inv()

        monkeypatch.setattr(playback_accel, "invalidate_accel_config_cache", _spy_inv)
        assert watcher.poll_once() == {"dl_changed": False, "acc_changed": False}
        with SessionCls() as db:
            playback_accel.save_accel_config(db, {"head_cache_enabled": True, "head_cache_mb_per_file": 24})
            db.commit()
        assert watcher.poll_once() == {"dl_changed": False, "acc_changed": False}
        assert len(invalidation_calls) == 0
        assert accel_invalidations["cnt"] == 1
    finally:
        playback_accel.invalidate_accel_config_cache()
        engine.dispose()


def test_m7_prefetch_head_2mb_anti_poisoning_proxy_and_isolated_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[M-7] 2MiB 预取使用独立 Session + 透传 proxy_url + 严验 Content-Range/Content-Type/长度防投毒 + OrderedDict。"""
    monkeypatch.setattr(playback_accel, "head_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(playback_accel, "get_cached_accel_config_fast", lambda: dict(playback_accel.DEFAULT_ACCEL_CONFIG))
    monkeypatch.setattr("app.core.net_safety.validate_outbound_url", lambda *a, **kw: None)
    # 若误用全局 _HOP_SESSION 直接爆错
    monkeypatch.setattr(
        dl2_redirect._HOP_SESSION,
        "get",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not use global _HOP_SESSION")),
    )

    seen_proxies: list[Any] = []
    scenarios: list[Any] = []

    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
            self.status_code = status
            self.headers = headers
            self._body = body

        def iter_content(self, chunk_size: int = 131072):
            yield self._body

        def close(self) -> None:
            return None

    def _fake_session_get(self, url, **kw):
        seen_proxies.append(kw.get("proxies"))
        return scenarios.pop(0)

    monkeypatch.setattr(dl2_prewarm.requests.Session, "get", _fake_session_get)

    link = SimpleNamespace(
        mode="proxy",
        url="https://quark-cdn.example/ep2.mkv",
        fid="fid_m7",
        size=1024,
        upstream_headers=(("Cookie", "a=1"),),
        proxy_url="http://127.0.0.1:7890",
    )

    # 1) 206 非 bytes 0- 开头 -> 拒绝落盘
    scenarios.append(_FakeResp(206, {"Content-Range": "bytes 100-1023/1024", "Content-Type": "video/x-matroska"}, b"X" * 924))
    assert dl2_prewarm._prefetch_proxy_drive_head_2mb("quark", "tv/ep2.mkv", link) is False
    assert playback_accel.get_head_chunk_slice("tv/ep2.mkv", 0, 10, drive_key="quark", fid="fid_m7", file_size=1024) is None

    # 2) 200 text/html 错误页 -> 拒绝落盘
    scenarios.append(_FakeResp(200, {"Content-Length": "1024", "Content-Type": "text/html; charset=utf-8"}, b"<html/>" + b" " * 1017))
    assert dl2_prewarm._prefetch_proxy_drive_head_2mb("quark", "tv/ep2.mkv", link) is False

    # 3) 206 截断短读（仅返回 512 < 1024） -> 拒绝落盘
    scenarios.append(_FakeResp(206, {"Content-Range": "bytes 0-1023/1024", "Content-Type": "video/x-matroska"}, b"B" * 512))
    assert dl2_prewarm._prefetch_proxy_drive_head_2mb("quark", "tv/ep2.mkv", link) is False

    # 4) 合法 206 bytes 0-1023/1024 且长度完整 -> 透传 proxy_url 并落盘
    scenarios.append(_FakeResp(206, {"Content-Range": "bytes 0-1023/1024", "Content-Type": "video/x-matroska"}, b"V" * 1024))
    assert dl2_prewarm._prefetch_proxy_drive_head_2mb("quark", "tv/ep2.mkv", link) is True
    assert seen_proxies[-1] == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
    assert playback_accel.get_head_chunk_slice("tv/ep2.mkv", 0, 15, drive_key="quark", fid="fid_m7", file_size=1024) == b"V" * 16
    assert isinstance(dl2_prewarm._NEXT_EP_RECENT, OrderedDict)


def test_m8_m9_m11_m12_mediainfo_anti_poisoning_cancel_symlink_namemax_and_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[M-8/M-9/M-11/M-12] 阻断跨剧侧车投毒、NaN/delay=0、双 target 独立配额、cancel_event 0ms 取消、软链逃逸与 NAME_MAX。"""
    # M-8: NaN 严格拦截
    with pytest.raises(ValueError):
        mediainfo_sync.normalize_playback_first_play_config({"delay_seconds": float("nan")}, strict=True)

    # M-8: 跨剧同 Season 01/S01E01.strm 绝对不匹配
    rel_set = {"剧集/庆余年/Season 01/S01E01.strm"}
    assert (
        mediainfo_sync._match_emby_path_to_changed_strm_strict(
            "/media/剧集/琅琊榜/Season 01/S01E01.strm",
            ["/media"],
            rel_set,
        )
        is None
    )
    # 完整路径精确命中
    assert (
        mediainfo_sync._match_emby_path_to_changed_strm_strict(
            "/media/剧集/庆余年/Season 01/S01E01.strm",
            ["/media"],
            rel_set,
        )
        == "剧集/庆余年/Season 01/S01E01.strm"
    )
    # 容器根不同但保留完整含剧名路径段时准确命中
    assert (
        mediainfo_sync._match_emby_path_to_changed_strm_strict(
            "/emby_mnt/剧集/庆余年/Season 01/S01E01.strm",
            ["/other"],
            rel_set,
        )
        == "剧集/庆余年/Season 01/S01E01.strm"
    )

    # M-8: _derive_local_search_terms 优先收集去重父目录而非被首剧集名耗尽配额
    terms = mediainfo_sync._derive_local_search_terms(
        [
            "剧集/庆余年/Season 01/S01E01.strm",
            "剧集/庆余年/Season 01/S01E02.strm",
            "剧集/三体/Season 01/S01E01.strm",
        ],
        max_terms=2,
    )
    assert terms == ["庆余年", "三体"]

    # M-12: NAME_MAX=255 拦截 & os.replace 异常必删 .strmtmp.*
    strm_root = tmp_path / "strm"
    strm_root.mkdir()
    long_sidecar = strm_root / ("a" * 250 + "-mediainfo.json")
    with pytest.raises(ValueError, match="255"):
        mediainfo_sync._atomic_write_json(long_sidecar, {"bit_rate": 1}, strm_root_resolved=strm_root.resolve())

    normal_sidecar = strm_root / "ok-mediainfo.json"
    monkeypatch.setattr(mediainfo_sync.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("EXDEV")))
    with pytest.raises(OSError):
        mediainfo_sync._atomic_write_json(normal_sidecar, {"bit_rate": 1}, strm_root_resolved=strm_root.resolve())
    assert list(strm_root.glob(".strmtmp.*")) == []

    # M-11: _collect_changed_strm_rels 拒绝指向 root 外部的软链或目录遍历
    outside = tmp_path / "outside.strm"
    outside.write_text("http://127.0.0.1/dl2/115/x.mkv", encoding="utf-8")
    good_dir = strm_root / "剧集" / "庆余年" / "Season 01"
    good_dir.mkdir(parents=True)
    good_strm = good_dir / "S01E01.strm"
    good_strm.write_text("http://127.0.0.1/dl2/189/剧集/庆余年/S01E01.mkv", encoding="utf-8")
    rels = mediainfo_sync._collect_changed_strm_rels(
        strm_root,
        changed_strm_paths=["../outside.strm", "剧集/庆余年/Season 01/S01E01.strm"],
        changed_dirs=None,
        hard_cap=10,
    )
    assert rels == ["剧集/庆余年/Season 01/S01E01.strm"]

    # M-8 + M-9: delay_seconds=0.0 不变 10s、cancel_event 0ms 取消、全失败含 message、双 target 独立配额
    engine, SessionCls = _make_isolated_db(tmp_path, "m8_mi.db")
    try:
        with SessionCls() as db:
            db.add_all(
                [
                    ExternalMediaTarget(name="Emby1", kind="emby", url="http://192.168.1.2:8096", token="tok1", enabled=True),
                    ExternalMediaTarget(name="JF2", kind="jellyfin", url="http://192.168.1.3:8096", token="tok2", enabled=True),
                ]
            )
            db.commit()

        # M-9: cancel_event 在 30s delay 期间 0ms 取消
        cancel_ev = threading.Event()
        threading.Timer(0.05, cancel_ev.set).start()
        t0 = time.monotonic()
        with SessionCls() as db:
            res_cancel = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=["剧集/庆余年/Season 01/S01E01.strm"],
                strm_root_dir=str(strm_root),
                config_override={"delay_seconds": 30.0},
                skip_delay=False,
                cancel_event=cancel_ev,
            )
        assert (time.monotonic() - t0) < 0.8
        assert res_cancel["skipped"] is True and res_cancel["reason"] == "cancelled"

        # M-8: 全失败 ok=False 且带顶层 message
        monkeypatch.setattr(mediainfo_sync, "validate_outbound_url", lambda *a, **kw: None)
        monkeypatch.setattr(
            mediainfo_sync,
            "_emby_or_jellyfin_libraries",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("conn refused api_key=SECRET123")),
        )
        with SessionCls() as db:
            res_fail = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=["剧集/庆余年/Season 01/S01E01.strm"],
                strm_root_dir=str(strm_root),
                config_override={"delay_seconds": 0.0},
                skip_delay=False,
            )
        assert res_fail["ok"] is False
        assert res_fail["message"]
        assert "SECRET123" not in res_fail["message"]

        # M-8: 双 target 独立 max_batch=1 配额 + 查询带 SortBy=DateCreated
        seen_params: list[dict[str, Any]] = []
        probed_targets: list[str] = []

        class _MockResp:
            def __init__(self, data: Any) -> None:
                self._data = data
                self.text = "ok"

            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                return self._data

        def _fake_req(method, base_url, sub_path, *, token, params=None, json_body=None, timeout=None):
            if sub_path == "/Items" or sub_path.endswith("/Items"):
                seen_params.append(dict(params or {}))
                return _MockResp(
                    {
                        "Items": [
                            {"Id": "id-1", "Path": "/media/剧集/庆余年/Season 01/S01E01.strm", "MediaSources": []},
                        ]
                    }
                )
            if sub_path == "/Users":
                return _MockResp([{"Id": "u1", "Policy": {"IsAdministrator": True}}])
            if "/PlaybackInfo" in sub_path:
                probed_targets.append(base_url)
                return _MockResp(
                    {"MediaSources": [{"Bitrate": 8000000, "RunTimeTicks": 36000000000, "MediaStreams": []}]}
                )
            return _MockResp([])

        monkeypatch.setattr(mediainfo_sync, "_emby_or_jellyfin_libraries", lambda *_a, **_kw: [{"locations": ["/media"]}])
        monkeypatch.setattr(mediainfo_sync, "_emby_or_jellyfin_request", _fake_req)
        with SessionCls() as db:
            res_dual = mediainfo_sync.preprobe_recent_strm_items(
                db,
                changed_strm_paths=["剧集/庆余年/Season 01/S01E01.strm"],
                strm_root_dir=str(strm_root),
                config_override={"delay_seconds": 0.0, "max_batch_items": 1, "write_sidecar_json": False},
                skip_delay=False,
                skip_sleep=True,
            )
        assert res_dual["ok"] is True
        assert len(probed_targets) == 2
        assert seen_params and seen_params[0].get("SortBy") == "DateCreated"
        assert seen_params[0].get("SortOrder") == "Descending"
    finally:
        engine.dispose()

    # M-9: PostIngestPipeline STAGE_ORDER 中 mediainfo_preprobe 后置于 cas 与 prewarm
    assert STAGE_ORDER.index("prewarm") < STAGE_ORDER.index("mediainfo_preprobe")
    assert STAGE_ORDER.index("cas") < STAGE_ORDER.index("mediainfo_preprobe")


def test_m10_strm_phase3_hooks_not_skipped_when_only_mediainfo_preprobe_wanted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[M-10] 仅开启 MediaInfo 预探测（mirror/refresh/nfo/prewarm 均为 False）时不早退，正常入队 PostIngestPipeline。"""
    enqueued: list[PostIngestRequest] = []
    monkeypatch.setattr(
        post_ingest_pipeline,
        "enqueue",
        lambda req: enqueued.append(req) or {"ok": True, "queued": True},
    )
    dl302_strm._dispatch_strm_phase3_post_hooks(
        config={"strm_mirror_sidecars": False, "strm_auto_refresh_media": False},
        root_dir="/strm",
        stats={
            "changed_dirs": ["剧集/庆余年/Season 01"],
            "changed_strm_paths": ["剧集/庆余年/Season 01/S01E01.strm"],
            "added_files": 1,
            "updated_files": 0,
            "prewarm_urls": [],
        },
        trigger="115_life_delta",
        account_id=5,
    )
    assert len(enqueued) == 1
    assert enqueued[0].want_mediainfo_preprobe is True
    assert enqueued[0].changed_strm_paths == ["剧集/庆余年/Season 01/S01E01.strm"]


def test_m13_head_cache_rfc5987_stream_proxy_webdav_and_strict_bool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[M-13] probe_redirect_head_meta 防毒、RFC5987 纯中文 stem 回退、stream_proxy 消除重复 CD 头、WebDAV 透传 client_ip、strict bool。"""
    # 1) RFC 5987 纯中文 stem 不生成 filename=".mkv"
    cd = dl2_primitives.build_rfc5987_content_disposition("剧集/庆余年.mkv")
    assert 'filename="video.mkv"' in cd
    assert 'filename=".mkv"' not in cd

    # 2) probe_redirect_head_meta 遇到 403 text/html 不覆写 MIME 也不写缓存，并清洗 fid="unknown"
    dl2_primitives.clear_head_meta_cache()
    monkeypatch.setattr("app.core.net_safety.validate_outbound_url", lambda *a, **kw: None)

    class _ErrResp:
        status_code = 403
        headers = {"Content-Type": "text/html", "Content-Length": "512"}

        def close(self) -> None:
            return None

    monkeypatch.setattr(dl2_redirect._HOP_SESSION, "get", lambda *a, **kw: _ErrResp())
    sz, ct = dl2_primitives.probe_redirect_head_meta(
        "https://cdn.example/a.mkv",
        cached_size=0,
        clean_path="tv/a.mkv",
        drive_key="115",
        fid="unknown",
    )
    assert sz is None
    assert ct == "video/x-matroska"
    assert len(dl2_primitives._HEAD_META_CACHE) == 0

    # apply_local_playback_invalidation(clear_dl2_cache=True) 清空 _HEAD_META_CACHE
    dl2_primitives._HEAD_META_CACHE[("115", "tv/a.mkv")] = (time.monotonic() + 600, 1234, "video/x-matroska")
    playback_sync.apply_local_playback_invalidation(clear_dl2_cache=True)
    assert len(dl2_primitives._HEAD_META_CACHE) == 0

    # 3) dl2_stream_proxy 大小写不敏感合并头，消除重复 content-disposition/Content-Disposition
    merged = dl2_stream_proxy._merge_headers_ci(
        {"content-disposition": 'attachment; filename="old.mkv"', "content-type": "video/x-matroska"},
        {"Content-Disposition": 'inline; filename="video.mkv"'},
    )
    cd_keys = [k for k in merged if k.lower() == "content-disposition"]
    assert cd_keys == ["Content-Disposition"]
    assert merged["Content-Disposition"] == 'inline; filename="video.mkv"'

    # 4) WebDAV HEAD 返回 Cache-Control: no-store
    from datetime import datetime, timezone

    entry = webdav_service.WebDavEntry(
        rel_path="tv/ep1.mkv",
        name="ep1.mkv",
        is_dir=False,
        kind="strm_video",
        size=1024,
        mtime_utc=datetime.now(timezone.utc),
        etag='"abc"',
        content_type="video/x-matroska",
    )
    head_resp = webdav_service.build_virtual_video_head_response(entry)
    assert "no-store" in str(head_resp.headers.get("cache-control") or "").lower()

    # 5) dl302_settings 严格布尔校验 bypass_intranet
    with pytest.raises(ApiError) as exc_info:
        dl302_settings.validate_proxy_targets(
            [
                {
                    "name": "Emby",
                    "type": "emby",
                    "target_url": "http://192.168.1.10:8096",
                    "listen_addr": ":8097",
                    "bypass_intranet": "false",
                }
            ]
        )
    assert exc_info.value.code == "VALIDATION_ERROR"
    parsed_targets = dl302_settings.parse_proxy_targets_json(
        '[{"id":"t1","name":"Emby","type":"emby","target_url":"http://192.168.1.10:8096","listen_addr":":8097","bypass_intranet":"false"}]'
    )
    assert parsed_targets[0]["bypass_intranet"] is False
