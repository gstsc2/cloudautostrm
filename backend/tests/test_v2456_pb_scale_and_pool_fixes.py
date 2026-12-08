"""v2.45.6 第十二区 #6 / #7 / #8 综合回归单测：
- P0 连接池雪崩止血：路由不注入长会话 get_db、前缀审计 Single-Flight/TTL/抽样、账号媒体计数游标缓存
- PB 级大库改造：游标分页流式读取、pending_queue 10k+ 分片不截断、批量刷新异步作业下沉 service 层
- 扫盘本地 DB 异常隔离：QueuePool TimeoutError 不被误判为上游网盘限流
- 静态门禁补齐：本地 check_static_f823 准确检出函数内 AnnAssign 未定义注解符号（对齐容器 Python 3.13）
"""

from __future__ import annotations

import inspect
from pathlib import Path
import sys
import threading
import time

import pytest
from sqlalchemy.exc import OperationalError, TimeoutError as SATimeoutError

from app.core.error_catalog import CATALOG
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl302_strm as strm_mod
from app.services import drive_account_lsdir_scan as scan_mod
from app.services import drive_account_lsdir_static_state as state_mod


@pytest.fixture(autouse=True)
def _reset_caches():
    strm_mod._invalidate_strm_derived_caches()
    yield
    strm_mod._invalidate_strm_derived_caches()


def _pool_timeout() -> SATimeoutError:
    return SATimeoutError("QueuePool limit of size 10 overflow 20 reached, connection timed out, timeout 30.00")


def test_heavy_readonly_routes_do_not_inject_db_and_error_code_registered():
    from app.api.routes import dl302_settings as routes

    for fn in (routes.get_dl302_strm_prefix_audit, routes.get_dl302_strm_preview):
        assert "db" not in inspect.signature(fn).parameters
    assert "STRM_PREVIEW_BUSY" in CATALOG


def test_prefix_audit_single_flight_ttl_and_sampling(monkeypatch, tmp_path):
    calls = {"n": 0}
    gate = threading.Event()

    class _DummySession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("app.db.session.SessionLocal", lambda: _DummySession())
    monkeypatch.setattr(strm_mod, "load_effective_strm_config", lambda db, **kw: {"strm_root_dir": "/nonexistent"})

    def _fake_impl(config, *, root_dir, max_files, **_kw):
        calls["n"] += 1
        gate.wait(timeout=2.0)
        return {"total_files": 1, "entries": [], "mismatch": False, "truncated": False}

    monkeypatch.setattr(strm_mod, "_audit_strm_prefixes_impl", _fake_impl)

    results: list[dict] = []
    threads = [threading.Thread(target=lambda: results.append(strm_mod.audit_strm_prefixes_cached())) for _ in range(5)]
    for t in threads:
        t.start()
    time.sleep(0.15)
    gate.set()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 5
    assert calls["n"] == 1

    strm_mod.audit_strm_prefixes_cached()
    assert calls["n"] == 1
    strm_mod.audit_strm_prefixes_cached(force=True)
    assert calls["n"] == 2
    strm_mod.invalidate_strm_prefix_audit_cache()
    strm_mod.audit_strm_prefixes_cached()
    assert calls["n"] == 3


def test_prefix_audit_samples_at_most_max_files(tmp_path):
    root = tmp_path / "strm"
    root.mkdir()
    for i in range(25):
        (root / f"m{i}.strm").write_text("http://10.0.0.1:5116/dl2/115/x.mp4", encoding="utf-8")

    sampled = strm_mod._audit_strm_prefixes_impl({"strm_root_dir": str(root)}, root_dir=None, max_files=10)
    assert sampled["total_files"] == 10
    assert sampled["truncated"] is True
    full = strm_mod._audit_strm_prefixes_impl({"strm_root_dir": str(root)}, root_dir=None, max_files=100)
    assert full["total_files"] == 25
    assert full["truncated"] is False


def test_iter_cached_media_items_batched_and_account_media_count_cache(db_session):
    acc = DriveAccount(
        name="115-pb",
        drive_type="115",
        cookie="UID=1; CID=2; SEID=3",
        config_json='{"lsdir_cache_path":"/媒体库","strm_scan_path":"/媒体库"}',
        enabled=True,
    )
    db_session.add(acc)
    db_session.flush()

    rows = []
    for i in range(450):
        rows.append(
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                fid=f"f-{i}",
                parent_fid="root",
                name=f"ep_{i:04d}.mkv",
                full_path=f"/媒体库/剧集/ep_{i:04d}.mkv",
                is_dir=False,
                size=1024,
            )
        )
    # 混入非视频文件与 staging 暂存目录，确认精准过滤
    rows.append(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="f-nfo",
            parent_fid="root",
            name="movie.nfo",
            full_path="/媒体库/剧集/movie.nfo",
            is_dir=False,
            size=100,
        )
    )
    rows.append(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="f-stg",
            parent_fid="root",
            name="raw.mkv",
            full_path="/媒体库/转存目录/raw.mkv",
            is_dir=False,
            size=1024,
        )
    )
    db_session.add_all(rows)
    db_session.commit()

    batched = list(strm_mod.iter_cached_media_items_batched(db_session, acc.id, "/媒体库", batch_size=200))
    assert len(batched) == 451  # 含 staging，不含 .nfo

    class _Src:
        scan_base_path = "/媒体库"
        allowed_exts = None

    cnt1 = strm_mod._count_account_cached_media_fast(
        db_session,
        account_id=acc.id,
        sources=[_Src()],
        cache_total=len(rows),
        last_scanned=None,
    )
    assert cnt1 == 450  # 排除 .nfo 与 待转存 staging

    # 第二次带相同签名直接命中缓存
    cnt2 = strm_mod._count_account_cached_media_fast(
        db_session,
        account_id=acc.id,
        sources=[_Src()],
        cache_total=len(rows),
        last_scanned=None,
    )
    assert cnt2 == 450


def test_local_db_error_not_treated_as_cloud_rate_limit():
    exc = _pool_timeout()
    assert scan_mod._is_local_db_error(exc) is True
    assert scan_mod._is_rate_limit_or_transient_error(exc) is False

    try:
        try:
            raise _pool_timeout()
        except SATimeoutError as inner:
            raise RuntimeError("persist failed") from inner
    except RuntimeError as wrapped:
        assert scan_mod._is_local_db_error(wrapped) is True
        assert scan_mod._is_rate_limit_or_transient_error(wrapped) is False

    assert scan_mod._is_rate_limit_or_transient_error(Exception("read timed out")) is True
    assert scan_mod._is_rate_limit_or_transient_error(Exception("HTTP 429 too many requests")) is True


def test_persist_local_db_backoff_and_pause():
    attempts = {"n": 0}

    def _flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise _pool_timeout()
        return ["ok"]

    assert scan_mod._persist_with_local_db_backoff(_flaky, is_paused=lambda: False, delays=(0.0, 0.0, 0.0)) == ["ok"]
    assert attempts["n"] == 3

    with pytest.raises(scan_mod._LocalDbPersistError) as ei:
        scan_mod._persist_with_local_db_backoff(
            lambda: (_ for _ in ()).throw(_pool_timeout()),
            is_paused=lambda: False,
            delays=(0.0,),
        )
    assert scan_mod._is_rate_limit_or_transient_error(ei.value) is False

    paused_attempts = {"n": 0}

    def _op_err():
        paused_attempts["n"] += 1
        raise OperationalError("stmt", {}, Exception("connection lost"))

    with pytest.raises(scan_mod._LocalDbPersistError):
        scan_mod._persist_with_local_db_backoff(_op_err, is_paused=lambda: True, delays=(5.0, 5.0))
    assert paused_attempts["n"] == 1


def test_pb_checkpoint_pending_queue_sharding_without_truncation(monkeypatch, tmp_path):
    monkeypatch.setattr(state_mod, "resolve_drive_account_lsdir_scan_state_dir", lambda: str(tmp_path))
    monkeypatch.setattr(state_mod, "ensure_drive_account_lsdir_scan_state_dir", lambda: str(tmp_path))

    big_queue = [
        {
            "fid": f"fid_{i}",
            "full_path": f"/媒体库/dir_{i}",
            "recursive": True,
            "is_static": True,
            "excluded_subtrees": [],
        }
        for i in range(12500)
    ]
    saved = state_mod.save_lsdir_scan_checkpoint(
        99,
        "115",
        base_path="/媒体库",
        signature="sig-pb",
        pending_queue=big_queue,
        visited_keys=[["root", True]],
        scanned_dirs=500,
        cached_items=50000,
    )
    cp_meta = saved["checkpoint"]
    assert cp_meta["queue_total"] == 12500
    assert cp_meta["truncated"] is False
    assert len(cp_meta["queue_shards"]) == 2

    loaded = state_mod.load_lsdir_scan_checkpoint(99, "115", base_path="/媒体库", signature="sig-pb")
    assert loaded is not None
    assert len(loaded["pending_queue"]) == 12500
    assert loaded["pending_queue"][-1]["fid"] == "fid_12499"

    state_mod.clear_lsdir_scan_state(99, "115")
    assert list(tmp_path.glob("lsdir_scan_queue_*")) == []


def test_batch_lsdir_refresh_async_job_in_service(monkeypatch):
    class _FakeStats:
        scanned_dirs = 3
        cached_items = 42

    monkeypatch.setattr(scan_mod, "refresh_drive_account_lsdir_paths", lambda *a, **kw: _FakeStats())
    resp = scan_mod.submit_batch_lsdir_cache_refresh_job([(7, "115-main", ["/媒体库"])])
    assert resp["ok"] is True
    assert resp["queued"] is True
    job_id = resp["job_id"]

    deadline = time.monotonic() + 3.0
    job = scan_mod.get_batch_lsdir_cache_refresh_job(job_id)
    while not job.get("finished") and time.monotonic() < deadline:
        time.sleep(0.05)
        job = scan_mod.get_batch_lsdir_cache_refresh_job(job_id)

    assert job["found"] is True
    assert job["status"] == "completed"
    assert job["completed_accounts"] == 1
    assert job["refreshed"][0]["scanned_dirs"] == 3
    assert job["refreshed"][0]["cached_items"] == 42


def test_check_static_f823_catches_undefined_local_annotation(tmp_path):
    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import check_static_f823 as f823

    bad_file = tmp_path / "sample_bad.py"
    bad_file.write_text("def demo():\n    x: dict[str, Any] = {}\n    return x\n", encoding="utf-8")
    issues = f823.find_undefined_names(tmp_path)
    assert any("undefined name 'Any'" in item for item in issues)


def test_coordinator_single_flight_coalesces_five_dir_picker_calls():
    from app.services import cache_freshness_coordinator as cfc

    cfc.reset_coordinator_state()
    cfc.register_dirty_drain_handler(None)
    try:
        call_count = 0
        call_lock = threading.Lock()
        barrier = threading.Barrier(5)

        def _slow_refresh():
            nonlocal call_count
            with call_lock:
                call_count += 1
            time.sleep(0.12)
            return {"ok": True, "items": ["movie.mkv"]}

        results = []
        res_lock = threading.Lock()
        acc = {"id": 501, "name": "115-main", "drive_type": "115"}

        def _worker():
            barrier.wait()
            dec = cfc.ensure_fresh(
                None,
                acc,
                "/媒体库/剧集",
                intent="dir_picker",
                cache_age_seconds=90.0,
                refresh_fn=_slow_refresh,
            )
            with res_lock:
                results.append(dec)

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert len(results) == 5
        assert call_count == 1
        stats = cfc.snapshot_coordinator_stats()
        assert stats["coalesced_count"] >= 4
    finally:
        cfc.reset_coordinator_state()


def test_coordinator_track_mutation_marks_dirty_on_exception_and_clears_adapter_cache():
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.services import cache_freshness_coordinator as cfc

    cfc.reset_coordinator_state()
    drained = []
    done_ev = threading.Event()

    def _fake_drain(account_id: int, paths: list[str], source: str):
        drained.append((account_id, list(paths), source))
        done_ev.set()

    cfc.register_dirty_drain_handler(_fake_drain)
    # 预先放入两个账号的模拟适配器缓存，验证仅精确失效目标账号，不误清其他账号
    with AdapterFactory._cache_lock:
        AdapterFactory._instance_cache["quark:quark-main:0:0"] = object()
        AdapterFactory._instance_cache["115:other-acc:0:0"] = object()
    try:
        acc = {"id": 502, "name": "quark-main", "drive_type": "quark"}
        with pytest.raises(RuntimeError):
            with cfc.track_mutation(
                acc,
                ["/影视/电影/2026", "/影视/电影", "/影视/综艺"],
                write_through_done=False,
                invalidate_adapter_cache=True,
                debounce_seconds=0.1,
                source="test.batch",
            ):
                raise RuntimeError("mid-batch abort")

        with AdapterFactory._cache_lock:
            assert "quark:quark-main:0:0" not in AdapterFactory._instance_cache
            assert "115:other-acc:0:0" in AdapterFactory._instance_cache

        snap = cfc.snapshot_coordinator_stats()
        assert snap["pending_dirty_dirs"]["502"] == ["/影视/电影", "/影视/综艺"]
        assert snap["adapter_cache_invalidations"] >= 1
        assert done_ev.wait(timeout=3.0)
        assert drained == [(502, ["/影视/电影", "/影视/综艺"], "test.batch")]
    finally:
        with AdapterFactory._cache_lock:
            AdapterFactory._instance_cache.pop("quark:quark-main:0:0", None)
            AdapterFactory._instance_cache.pop("115:other-acc:0:0", None)
        cfc.register_dirty_drain_handler(None)
        cfc.reset_coordinator_state()


def test_coordinator_self_heal_bypasses_cooldown_and_strm_drains_dirty_and_mtime_probe(db_session):
    from app.services import cache_freshness_coordinator as cfc
    from app.services import diagnostics

    cfc.reset_coordinator_state()
    drained = []
    cfc.register_dirty_drain_handler(lambda acc_id, paths, src: drained.append((acc_id, list(paths), src)))
    try:
        acc = {"id": 503, "name": "115-sub", "drive_type": "115"}
        calls = {"n": 0}

        def _refresh():
            calls["n"] += 1
            return {"n": calls["n"]}

        # 常规刷新后进入冷却
        d1 = cfc.ensure_fresh(None, acc, "/媒体库/电影", intent="dir_picker", cache_age_seconds=120.0, refresh_fn=_refresh)
        assert d1.action == "sync_refreshed"
        d2 = cfc.ensure_fresh(None, acc, "/媒体库/电影", intent="dir_picker", cache_age_seconds=120.0, refresh_fn=_refresh)
        assert d2.action == "cooldown_skip"
        assert calls["n"] == 1

        # 外部改盘撞错自愈绕过 15s 普通冷却
        heal = cfc.report_cache_miss_and_heal(None, acc, "/媒体库/电影", refresh_fn=_refresh)
        assert heal["healed"] is True
        assert calls["n"] == 2
        assert cfc.snapshot_coordinator_stats()["self_heal_hits"] == 1

        # 标脏后 STRM 消费方 ensure_fresh(intent="strm_sync") 自动消化脏目录；无脏时 0 请求
        cfc.notify_mutation(acc, ["/媒体库/剧集/新番"], write_through_done=False, debounce_seconds=30.0)
        d_strm = cfc.ensure_fresh(None, acc, "/媒体库", intent="strm_sync")
        assert d_strm.action == "drained_dirty"
        assert d_strm.dirty_paths_drained == ["/媒体库/剧集/新番"]
        d_strm2 = cfc.ensure_fresh(None, acc, "/媒体库", intent="strm_sync")
        assert d_strm2.action == "use_cache"

        # 父目录 mtime 轻探针
        assert cfc.probe_parent_mtime_changed(acc, "/媒体库/电影", "1700000001") is False
        assert cfc.probe_parent_mtime_changed(acc, "/媒体库/电影", "1700000001") is False
        assert cfc.probe_parent_mtime_changed(acc, "/媒体库/电影", "1700000099") is True

        # 诊断状态包含完整 cache_freshness 指标
        diag_status = diagnostics.get_diagnostic_status(db_session)
        assert "cache_freshness" in diag_status
        cf_snap = diag_status["cache_freshness"]
        for k in ("pending_dirty_dirs", "inflight_refreshes", "coalesced_count", "self_heal_hits"):
            assert k in cf_snap
    finally:
        cfc.register_dirty_drain_handler(None)
        cfc.reset_coordinator_state()
