"""v2.21.0 R2-136: 旁路 302 首播优化（连接池复用、1800s 缓存、single-flight、异步预热、分段埋点与 warm_hit_ratio）。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from unittest.mock import patch

from fastapi.testclient import TestClient
import requests

from app.db.session import get_db
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl2_redirect


def _make_hop_resp(status_code: int, location: str = "") -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    if location:
        resp.headers["Location"] = location
    resp._content = b""
    return resp


def test_r2136_hop_session_pool_headers_prewarm_and_stats(db_session, monkeypatch):
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl2_redirect.dl2_stats.reset()
    dl2_redirect.invalidate_dl2_routing_policy_cache()
    monkeypatch.delenv("DL2_CACHE_TTL", raising=False)

    # 验证模块级连接池配置与默认缓存参数
    assert dl2_redirect.get_dl2_cache_ttl() == 1800
    assert dl2_redirect.dl2_link_cache._maxsize == 8192
    https_adapter = dl2_redirect._HOP_SESSION.get_adapter("https://download.cloud.189.cn")
    assert https_adapter._pool_connections == 8
    assert https_adapter._pool_maxsize == 16

    acc = DriveAccount(
        name="天翼首播测试",
        drive_type="cloud189",
        cookie="SSON=ok",
        config_json=json.dumps({"ssoncookie": "ok", "lsdir_cache_path": "/媒体库"}),
        enabled=True,
        is_default=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()

    cache_row = DriveAccountLsdirCache(
        account_id=acc.id,
        drive_type="cloud189",
        fid="fid_ep01",
        parent_fid="dir_1",
        full_path="/媒体库/电视剧/父子刑警.S01E01.mkv",
        name="父子刑警.S01E01.mkv",
        is_dir=False,
        size=102400,
    )
    db_session.add(cache_row)
    db_session.commit()

    hop_calls = 0
    closed_count = 0

    class _TrackedResp(requests.Response):
        def close(self):
            nonlocal closed_count
            closed_count += 1
            super().close()

    def _fake_hop_get(url, **kwargs):
        nonlocal hop_calls
        hop_calls += 1
        assert kwargs.get("allow_redirects") is False
        assert kwargs.get("stream") is False
        r = _TrackedResp()
        r.status_code = 302
        r.headers["Location"] = "https://m189.ctyunxs.cn/final/ep01.mkv?x-amz-Expires=3600"
        r._content = b""
        return r

    class _Fake189:
        is_active = True

        def get_download_url_by_fid(self, fid, user_agent=""):
            return f"https://download.cloud.189.cn/hop/{fid}"

        def resolve_download_by_path(self, path, user_agent=""):
            return {"url": "https://download.cloud.189.cn/hop/fallback", "fid": "fid_fb"}

    monkeypatch.setattr(dl2_redirect._HOP_SESSION, "get", _fake_hop_get)

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        with patch.object(AdapterFactory, "create_adapter", return_value=_Fake189()):
            # 1) 预热提取与执行（含 quark 自动跳过，仅保留 189）
            targets = dl2_redirect.extract_dl2_prewarm_targets(
                [
                    "http://127.0.0.1:5116/dl/quark/ignored.mkv",
                    "http://127.0.0.1:5116/dl/189/%E7%94%B5%E8%A7%86%E5%89%A7/%E7%88%B6%E5%AD%90%E5%88%91%E8%AD%A6.S01E01.mkv",
                ]
            )
            assert len(targets) == 1
            class _NoCloseSessionProxy:
                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def close(self):
                    return None

            warmed = dl2_redirect.prewarm_dl2_targets_sync(
                targets,
                db_session_factory=lambda: _NoCloseSessionProxy(db_session),
                pacing_seconds=0.0,
                max_workers=1,
            )
            # 避免 prewarm worker close 测试 session 的影响（重新确认仍可查询）
            assert warmed == 1
            assert hop_calls == 1
            assert closed_count == 1

            # 2) 首播命中预热缓存 → X-DL2-Cache: prewarm，且不触发新的 hop
            dl2_tok = dl2_redirect.get_dl2_playback_options(db_session).get("dl2_url_token") or ""
            tok_hdr = {"X-DL2-Token": dl2_tok} if dl2_tok else {}
            client = TestClient(app, raise_server_exceptions=False)
            r_warm = client.get(
                "/dl2/189/%E7%94%B5%E8%A7%86%E5%89%A7/%E7%88%B6%E5%AD%90%E5%88%91%E8%AD%A6.S01E01.mkv",
                headers=tok_hdr,
                follow_redirects=False,
            )
            assert r_warm.status_code == 307
            assert r_warm.headers["x-dl2-cache"] == "prewarm"
            assert "x-dl2-resolve-ms" in r_warm.headers
            assert "x-dl2-hop-ms" in r_warm.headers
            assert r_warm.headers["location"].startswith("https://m189.ctyunxs.cn/final/ep01.mkv")
            assert hop_calls == 1

            # 3) 第二次播放同一文件 → X-DL2-Cache: hit
            r_hit = client.get(
                "/dl2/189/%E7%94%B5%E8%A7%86%E5%89%A7/%E7%88%B6%E5%AD%90%E5%88%91%E8%AD%A6.S01E01.mkv",
                headers=tok_hdr,
                follow_redirects=False,
            )
            assert r_hit.status_code == 307
            assert r_hit.headers["x-dl2-cache"] == "hit"
            assert hop_calls == 1

            # 4) 验证 /api/dl2/stats 的 by_stage 与 warm_hit_ratio
            snap = dl2_redirect.dl2_stats.snapshot()
            assert snap["prewarm_populated"] == 1
            assert snap["prewarm_hits"] == 1
            assert snap["warm_hit_ratio"] == 1.0
            assert snap["resolve_count"] == 1
            assert snap["by_stage"]["resolve_p50_ms"] is not None
            assert snap["by_stage"]["hop_p50_ms"] is not None
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_r2136_single_flight_5_concurrent_only_resolves_once(db_session, monkeypatch):
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl2_redirect.dl2_stats.reset()
    dl2_redirect.invalidate_dl2_routing_policy_cache()

    acc = DriveAccount(
        name="天翼并发测试",
        drive_type="cloud189",
        cookie="SSON=ok",
        config_json=json.dumps({"ssoncookie": "ok", "lsdir_cache_path": "/媒体库"}),
        enabled=True,
        is_default=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()

    resolve_calls = 0
    resolve_lock = threading.Lock()
    barrier_started = threading.Event()

    class _Slow189:
        is_active = True

        def resolve_download_by_path(self, path, user_agent=""):
            nonlocal resolve_calls
            with resolve_lock:
                resolve_calls += 1
            barrier_started.set()
            time.sleep(0.15)
            return {"url": "https://download.cloud.189.cn/hop/concurrent", "fid": "fid_sf"}

    monkeypatch.setattr(
        dl2_redirect._HOP_SESSION,
        "get",
        lambda url, **kw: _make_hop_resp(302, "https://m189.ctyunxs.cn/final/sf.mkv"),
    )

    # 避免并发线程共享同一个 SQLAlchemy Session：使用纯快照对象作为账号
    from types import SimpleNamespace

    acc_snap = SimpleNamespace(
        id=int(acc.id),
        name=str(acc.name),
        drive_type=str(acc.drive_type),
        cookie=str(acc.cookie),
        config_json=str(acc.config_json),
        enabled=True,
        is_default=True,
        runtime_status="active",
    )
    from app.services.dl2_redirect_parts import pool_cache

    monkeypatch.setattr(dl2_redirect, "_select_account", lambda db, dt: acc_snap)
    monkeypatch.setattr(dl2_redirect, "_select_accounts", lambda db, dt: [acc_snap])
    monkeypatch.setattr(dl2_redirect, "get_dl2_routing_policy", lambda db: ("priority", True))
    monkeypatch.setattr(dl2_redirect, "_lookup_cached_meta", lambda db, aid, cands: (None, False, 2048))
    monkeypatch.setattr(
        pool_cache,
        "lookup_cached_meta_batch",
        lambda db, missing_metas, clean_path: {int(acc.id): (["/剧/Concurrent.S01E05.mkv"], None, False, 2048, "")},
    )
    # 预先填充播放路由配置缓存，避免 5 个并发线程同时使用共享测试 db_session 触发 SQLite 并发访问冲突
    dl2_redirect.get_dl2_playback_options(db_session)

    with patch.object(AdapterFactory, "create_adapter", return_value=_Slow189()):
        def _worker(_idx: int):
            return dl2_redirect.resolve_for_redirect(db_session, "189", "剧/Concurrent.S01E05.mkv")

        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = [pool.submit(_worker, i) for i in range(5)]
            results = [f.result(timeout=10) for f in futs]

    assert len(results) == 5
    assert all(r[0].url == "https://m189.ctyunxs.cn/final/sf.mkv" for r in results)
    assert resolve_calls == 1
    assert dl2_redirect.dl2_stats.snapshot()["resolve_count"] == 1
