"""Item 22 P1 (M3): BackgroundJobManager 统一收口、submit_ephemeral、死锁守卫与 Tier 1/2/Ephemeral 迁移回归测试。"""

from __future__ import annotations

import ast
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.models.drive_account import DriveAccount
from app.services import (
    cache_freshness_coordinator,
    drive_account_signin_jobs,
    library_migrate,
    native_cas,
    sync_task_triggers,
    telegram_capture,
    wecom_agent,
)
from app.services.background_jobs import (
    BackgroundJobExecutorProxy,
    BackgroundJobManager,
    JobContext,
    assert_no_nested_wait,
    background_job_manager,
    is_in_worker_pool,
)
from app.services.dl2_redirect_parts import prewarm as dl2_prewarm
from app.services.dl2_redirect_parts import router as dl2_router
from app.services.dl302_strm_parts import jobs as strm_jobs
from app.services.dl302_strm_parts import preview as strm_preview
from app.services.library_repair import jobs_store as repair_jobs_store
from app.services.monitor_organize import internal_hook
from app.services.notifications import legacy_notify, task_notify


def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# ---------------------------------------------------------------------------
# 1. BackgroundJobManager: namespace metadata, stats(), submit_ephemeral(), deadlock guard, Proxy
# ---------------------------------------------------------------------------


def test_manager_stats_namespace_meta_and_ephemeral_pool():
    mgr = BackgroundJobManager(max_workers=4, max_retained_per_namespace=5, ephemeral_max_workers=4)
    try:
        gate = threading.Event()
        started = threading.Event()

        def _job(ctx: JobContext):
            started.set()
            gate.wait(timeout=3.0)
            return "ok"

        snap = mgr.submit(
            "strm_sync",
            _job,
            name="测试同步",
            max_concurrency=2,
            priority="high",
            namespace_label="自定义 STRM 同步",
        )
        assert _wait_until(started.is_set, timeout=2.0)

        eph_gate = threading.Event()
        eph_started = threading.Event()

        def _eph():
            eph_started.set()
            eph_gate.wait(timeout=3.0)
            return 42

        fut = mgr.submit_ephemeral(_eph, name="test-eph")
        assert isinstance(fut, Future)
        assert _wait_until(eph_started.is_set, timeout=2.0)

        st = mgr.stats()
        assert st["max_workers"] == 4
        assert st["running_total"] >= 1
        assert st["shutdown"] is False
        assert st["ephemeral"]["max_workers"] == 4
        assert st["ephemeral"]["running"] >= 1
        assert st["ephemeral"]["submitted_total"] >= 1
        ns = st["namespaces"]["strm_sync"]
        assert ns["max_concurrency"] == 2
        assert ns["priority"] == "high"
        assert ns["label"] == "自定义 STRM 同步"

        gate.set()
        eph_gate.set()
        assert fut.result(timeout=3.0) == 42
        assert _wait_until(lambda: (mgr.get("strm_sync", snap["job_id"]) or {}).get("finished"), timeout=3.0)
    finally:
        mgr.shutdown(wait_seconds=3.0)

    assert mgr.stats()["shutdown"] is True
    assert mgr.submit_ephemeral(lambda: 1, name="after-sd") is None


def test_ephemeral_error_handling_and_shutdown_drain():
    mgr = BackgroundJobManager(max_workers=2, ephemeral_max_workers=2)
    drained = threading.Event()
    try:
        # ignore_errors=True swallows exception cleanly
        fut_ok = mgr.submit_ephemeral(
            lambda: (_ for _ in ()).throw(ValueError("boom")),
            name="ignored-boom",
            ignore_errors=True,
        )
        assert fut_ok is not None
        assert fut_ok.result(timeout=3.0) is None

        # ignore_errors=False propagates exception on Future
        fut_err = mgr.submit_ephemeral(
            lambda: (_ for _ in ()).throw(RuntimeError("loud-boom")),
            name="loud-boom",
            ignore_errors=False,
        )
        assert fut_err is not None
        with pytest.raises(RuntimeError, match="loud-boom"):
            fut_err.result(timeout=3.0)

        # shutdown drains running ephemeral job
        entered = threading.Event()

        def _slow_eph():
            entered.set()
            time.sleep(0.08)
            drained.set()

        mgr.submit_ephemeral(_slow_eph, name="drain-me")
        assert _wait_until(entered.is_set, timeout=2.0)
    finally:
        mgr.shutdown(wait_seconds=3.0)
    assert drained.is_set() is True


def test_nested_pool_deadlock_guard_raises_for_same_pool_and_allows_fire_and_forget():
    mgr = BackgroundJobManager(max_workers=2, ephemeral_max_workers=2)
    try:
        assert is_in_worker_pool() is False

        def _main_worker_nested_wait(ctx: JobContext):
            assert is_in_worker_pool("main") is True
            assert is_in_worker_pool("ephemeral") is False
            child = mgr.submit("child_ns", lambda _c: "child", name="child")
            # Attempting to synchronously wait on same-pool job MUST raise immediately
            mgr.wait_for_job("child_ns", child["job_id"], timeout=1.0)

        res = mgr.submit("main_ns", _main_worker_nested_wait, name="nested-wait")
        assert _wait_until(lambda: (mgr.get("main_ns", res["job_id"]) or {}).get("finished"), timeout=3.0)
        done = mgr.get("main_ns", res["job_id"])
        assert done is not None
        assert done["status"] == "failed"
        assert "deadlock" in str(done.get("error") or "").lower()

        # Ephemeral worker calling assert_no_nested_wait("ephemeral") raises
        def _eph_check():
            assert is_in_worker_pool("ephemeral") is True
            assert_no_nested_wait("ephemeral")

        fut = mgr.submit_ephemeral(_eph_check, name="eph-guard", ignore_errors=False)
        assert fut is not None
        with pytest.raises(RuntimeError, match="deadlock"):
            fut.result(timeout=3.0)

        # Non-blocking fire-and-forget + sync=True inline inside worker succeed cleanly
        def _main_fire_and_forget(ctx: JobContext):
            inline = mgr.submit("inline_ns", lambda _c: "inline_ok", name="inline", sync=True)
            assert inline["result"] == "inline_ok"
            mgr.submit_ephemeral(lambda: "bg_ok", name="cross-pool")
            return "parent_ok"

        ok_snap = mgr.submit("main_ns", _main_fire_and_forget, name="parent")
        done_ok = mgr.wait_for_job("main_ns", ok_snap["job_id"], timeout=3.0)
        assert done_ok is not None and done_ok["status"] == "completed"
        assert done_ok["result"] == "parent_ok"
    finally:
        mgr.shutdown(wait_seconds=3.0)


def test_background_job_executor_proxy_contract():
    proxy = BackgroundJobExecutorProxy("proxy_test", max_workers=2)
    assert not isinstance(proxy, ThreadPoolExecutor)
    assert proxy._max_workers == 2
    assert proxy.max_workers == 2

    fut = proxy.submit(lambda a, b=3: a + b, 4, b=5)
    assert isinstance(fut, Future)
    assert fut.result(timeout=3.0) == 9

    proxy.shutdown(wait=False)
    # Lazy rebuild semantics on re-submit after shutdown
    fut2 = proxy.submit(lambda: "after_sd")
    assert fut2.result(timeout=3.0) == "after_sd"


# ---------------------------------------------------------------------------
# 2. Coordinator & Internal Hook & Tier 1 Migrations
# ---------------------------------------------------------------------------


def test_coordinator_and_internal_hook_use_submit_ephemeral(monkeypatch):
    cache_freshness_coordinator.reset_coordinator_state()
    calls: list[str] = []
    orig_eph = background_job_manager.submit_ephemeral

    def _spy_eph(fn, *, name="ephemeral", ignore_errors=True):
        calls.append(name)
        return orig_eph(fn, name=name, ignore_errors=ignore_errors)

    monkeypatch.setattr(background_job_manager, "submit_ephemeral", _spy_eph)

    done_ev = threading.Event()
    dec = cache_freshness_coordinator.ensure_fresh(
        None,
        {"id": 91, "name": "acc91", "drive_type": "cloud189"},
        "/Movies",
        intent="browse",
        cache_age_seconds=9999.0,
        soft_ttl_seconds=60.0,
        refresh_fn=lambda: (done_ev.set(), "refreshed")[1],
    )
    assert dec.action == "bg_refresh_queued"
    assert _wait_until(done_ev.is_set, timeout=3.0)
    assert "cache_bg_refresh" in calls

    # internal_hook uses submit_ephemeral and compat shutdown is callable
    dispatched = threading.Event()
    internal_hook.set_internal_hook_dispatcher_for_test(lambda sid, rels: dispatched.set())
    try:
        internal_hook._SHUTDOWN.clear()
        internal_hook._flush_hook(123)
        assert _wait_until(dispatched.is_set, timeout=3.0)
        assert any(c.startswith("monitor-internal-hook-") for c in calls)
    finally:
        internal_hook.set_internal_hook_dispatcher_for_test(None)
        internal_hook.shutdown_internal_hook_executor(wait=False)
        internal_hook._SHUTDOWN.clear()
        cache_freshness_coordinator.reset_coordinator_state()


def test_tier1_drive_signin_sync_trigger_repair_and_tg_capture(monkeypatch):
    # 1) drive_signin
    done_signin = threading.Event()
    monkeypatch.setattr(
        drive_account_signin_jobs,
        "sign_in_drive_account",
        lambda db, acc_id: (done_signin.set(), {"ok": True, "message": f"signed-{acc_id}"})[1],
    )
    signin_job = drive_account_signin_jobs.submit_drive_account_signin_job(77)
    assert _wait_until(done_signin.is_set, timeout=3.0)
    assert _wait_until(
        lambda: drive_account_signin_jobs.get_drive_account_signin_job(signin_job["job_id"])["status"] == "succeeded",
        timeout=3.0,
    )
    drive_account_signin_jobs.shutdown_drive_signin_executor(wait=False)

    # 2) sync_trigger
    ran_uids: list[list[str]] = []
    ran_ev = threading.Event()
    monkeypatch.setattr(
        sync_task_triggers,
        "_run_sync_tasks_by_uids",
        lambda uids, src: (ran_uids.append(list(uids)), ran_ev.set()),
    )
    sync_task_triggers.trigger_sync_tasks_by_sync_uids(["u_1"], source="test_m3")
    assert _wait_until(ran_ev.is_set, timeout=3.0)
    assert ran_uids == [["u_1"]]
    sync_task_triggers.shutdown_sync_trigger_executor(wait=False)

    # 3) library_repair: cancel via background_job_manager propagates to cancel_ev
    assert not isinstance(repair_jobs_store._REPAIR_EXECUTOR, ThreadPoolExecutor)
    entered_rep = threading.Event()
    saw_cancel = threading.Event()

    def _fake_preview(db, *, cancel_event=None, **kw):
        entered_rep.set()
        while cancel_event is not None and not cancel_event.is_set():
            time.sleep(0.02)
        saw_cancel.set()
        raise repair_jobs_store._LibraryRepairCancelled("stopped")

    with patch("app.services.library_repair.service.preview_library_repair", side_effect=_fake_preview):
        rep_sub = repair_jobs_store.submit_library_repair_preview_job(root="/媒体库/测试M3", do_rename=True, do_move=False)
        jid = rep_sub["job_id"]
        assert _wait_until(entered_rep.is_set, timeout=3.0)
        background_job_manager.cancel("library_repair", jid)
        assert _wait_until(saw_cancel.is_set, timeout=3.0)
        assert _wait_until(lambda: repair_jobs_store.get_library_repair_job(jid)["status"] == "cancelled", timeout=3.0)
        repair_jobs_store.shutdown_library_repair_executor(wait=False)

    # 4) tg_share_capture proxy contract
    assert not isinstance(telegram_capture._TG_SHARE_EXECUTOR, ThreadPoolExecutor)
    assert telegram_capture._TG_SHARE_EXECUTOR._max_workers == 1


# ---------------------------------------------------------------------------
# 3. Tier 2 Migrations: library_migrate, strm_preview_bg, strm_sync, native_cas
# ---------------------------------------------------------------------------


def test_tier2_strm_sync_preserves_root_lock_and_rollback(db_session, tmp_path, monkeypatch):
    from app.services import dl302_strm

    root_dir = str(tmp_path / "strm_m3")
    cfg = {
        "strm_enabled": True,
        "strm_root_dir": root_dir,
        "strm_prefix_url": "http://127.0.0.1:5116",
    }
    lock_key = dl302_strm._strm_root_lock_key(root_dir)
    monkeypatch.setattr(dl302_strm, "load_effective_strm_config", lambda _db: cfg)
    monkeypatch.setattr(dl302_strm, "ensure_strm_prefix_url", lambda _db, _req, persist_if_empty=True: cfg["strm_prefix_url"])
    monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda _db: [])

    entered = threading.Event()
    release = threading.Event()

    def _fake_run_strm_sync(*a, **kw):
        entered.set()
        release.wait(timeout=3.0)
        return {"ok": True, "paused": bool(kw.get("cancel_event") and kw["cancel_event"].is_set()), "message": "done"}

    monkeypatch.setattr(dl302_strm, "run_strm_sync", _fake_run_strm_sync)

    try:
        res1 = strm_jobs.submit_strm_sync_job(db_session, mode="incremental", refresh_first=False)
        assert res1["ok"] is True
        assert _wait_until(entered.is_set, timeout=2.0)
        with dl302_strm._strm_sync_guard_lock:
            assert lock_key in dl302_strm._active_strm_sync_keys

        # Concurrent submit for same root reuses existing job
        res2 = strm_jobs.submit_strm_sync_job(db_session, mode="incremental", refresh_first=False)
        assert res2["ok"] is True and res2.get("reused") is True and res2["job_id"] == res1["job_id"]

        release.set()
        assert _wait_until(lambda: strm_jobs.get_strm_sync_job(res1["job_id"]).get("finished"), timeout=3.0)
        with dl302_strm._strm_sync_guard_lock:
            assert lock_key not in dl302_strm._active_strm_sync_keys

        # Submit failure rolls back _active_strm_sync_keys cleanly
        with patch.object(background_job_manager, "submit", side_effect=RuntimeError("submit_boom")):
            with pytest.raises(RuntimeError, match="submit_boom"):
                strm_jobs.submit_strm_sync_job(db_session, mode="incremental", refresh_first=False)
        with dl302_strm._strm_sync_guard_lock:
            assert lock_key not in dl302_strm._active_strm_sync_keys
    finally:
        with dl302_strm._strm_sync_guard_lock:
            dl302_strm._active_strm_sync_keys.discard(lock_key)


def test_tier2_strm_preview_bg_and_native_cas_and_library_migrate(db_session, tmp_path, monkeypatch):
    # 1) strm_preview_bg
    strm_preview._invalidate_preview_diff_cache()
    with strm_preview._preview_diff_lock:
        strm_preview._preview_diff_running = False
    done_prev = threading.Event()
    monkeypatch.setattr(
        strm_preview,
        "_preview_diff_worker",
        lambda pfx: (
            strm_preview._preview_diff_cache.update({"summary": {"planned_total": 1}, "prefix": pfx, "at": time.monotonic()}),
            strm_preview._preview_diff_lock.__enter__(),
            setattr(strm_preview, "_preview_diff_running", False),
            strm_preview._preview_diff_lock.__exit__(None, None, None),
            done_prev.set(),
        ),
    )
    summary, computing = strm_preview._get_preview_diff_summary("http://127.0.0.1:5116", spawn_bg=True)
    assert computing is True
    assert _wait_until(done_prev.is_set, timeout=3.0)

    # 2) native_cas proxy + _TASK_CONTROLS pause/cancel preservation
    assert not isinstance(native_cas._CAS_EXEC_POOL, ThreadPoolExecutor)
    assert native_cas._CAS_EXEC_POOL._max_workers == 2
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(tmp_path / "dl302_m3.db"))
    acc = DriveAccount(name="cas_m3", drive_type="cloud189", cookie="c=1", enabled=True)
    db_session.add(acc)
    db_session.flush()
    monkeypatch.setattr(
        native_cas,
        "_collect_target_files",
        lambda *a, **kw: [{"file_id": "f1", "file_path": "/Movies/A.mkv", "name": "A.mkv", "size": 100}],
    )
    entered_cas = threading.Event()
    saw_cas_cancel = threading.Event()

    def _fake_cas_worker(task_id, **kw):
        with native_cas._RUNTIME_LOCK:
            ctrl = native_cas._TASK_CONTROLS[task_id]
        entered_cas.set()
        while not ctrl["cancel"].is_set():
            time.sleep(0.02)
        saw_cas_cancel.set()

    monkeypatch.setattr(native_cas, "_execute_cas_task_worker", _fake_cas_worker)
    task = native_cas.submit_native_cas_task(
        db_session,
        account=acc,
        base_paths=["/Movies"],
        cas_root_dir="/cas",
        run_async=True,
    )
    tid = str(task["task_id"])
    assert _wait_until(entered_cas.is_set, timeout=3.0)
    native_cas.pause_native_cas_task(tid)
    assert native_cas._TASK_CONTROLS[tid]["pause"].is_set() is True
    native_cas.resume_native_cas_task(tid)
    assert native_cas._TASK_CONTROLS[tid]["pause"].is_set() is False
    native_cas.cancel_native_cas_task(tid)
    assert _wait_until(saw_cas_cancel.is_set, timeout=3.0)

    # 3) library_migrate native submits via background_job_manager & cancel propagates
    monkeypatch.setattr(
        library_migrate,
        "preflight",
        lambda *a, **kw: {
            "ok": True,
            "allowed": True,
            "scope": "work",
            "src_account": "src_m3",
            "dst_account": "dst_m3",
            "src_path": "/Movies/M3",
            "dst_path": "/Movies/M3",
            "src_files": 1,
            "src_bytes": 10,
        },
    )
    src_acc = DriveAccount(name="src_m3", drive_type="quark", cookie="c=1", enabled=True)
    dst_acc = DriveAccount(name="dst_m3", drive_type="cloud189", cookie="c=1", enabled=True)
    db_session.add_all([src_acc, dst_acc])
    db_session.commit()
    monkeypatch.setattr(library_migrate, "resolve_write_adapter", lambda _db, n: (MagicMock(), n))
    monkeypatch.setattr(library_migrate, "_collect", lambda *a, **kw: ([{"rel": "a.mkv", "size": 10, "fid": "f1"}], 10))
    mig_entered = threading.Event()
    mig_cancelled = threading.Event()

    def _fake_mig(job_id, *, files, cancel_event):
        mig_entered.set()
        while not cancel_event.is_set():
            time.sleep(0.02)
        mig_cancelled.set()

    monkeypatch.setattr(library_migrate, "_run_native_migrate_job", _fake_mig)
    mig_res = library_migrate.submit(
        db_session,
        work_path="/Movies/M3",
        src_account_name="src_m3",
        dst_account_name="dst_m3",
        transfer_backend="native",
        dry_run=False,
    )
    mid = int(mig_res["job_id"])
    assert _wait_until(mig_entered.is_set, timeout=3.0)
    library_migrate.cancel_job(db_session, mid)
    assert _wait_until(mig_cancelled.is_set, timeout=3.0)


# ---------------------------------------------------------------------------
# 4. Ephemeral Migrations + legacy_notify Sequential Dispatch + AST Gate
# ---------------------------------------------------------------------------


def test_ephemeral_migrations_and_legacy_notify_sequential_no_deadlock(monkeypatch):
    # 1) legacy_notify.send executes sequentially with 0 threading.Thread spawns even inside ephemeral worker
    called_order: list[str] = []

    def _fake_bark(title, content):
        called_order.append(f"bark:{title}")
        return {"channel": "bark", "ok": True, "error": None}

    def _fake_tg(title, content):
        called_order.append(f"tg:{title}")
        return {"channel": "telegram", "ok": True, "error": None}

    monkeypatch.setattr(legacy_notify, "add_notify_function", lambda: [_fake_bark, _fake_tg])

    # Run inside an ephemeral pool worker to prove zero nested-pool deadlock
    fut = background_job_manager.submit_ephemeral(
        lambda: legacy_notify.send("hello", "world", ignore_default_config=True),
        name="test-legacy-notify-in-eph",
        ignore_errors=False,
    )
    assert fut is not None
    res = fut.result(timeout=3.0)
    assert len(res) == 2
    assert called_order == ["bark:hello", "tg:hello"]

    # 2) Ephemeral callables submit to background_job_manager.submit_ephemeral
    eph_names: list[str] = []
    orig_eph = background_job_manager.submit_ephemeral

    def _spy_eph(fn, *, name="ephemeral", ignore_errors=True):
        eph_names.append(name)
        return orig_eph(fn, name=name, ignore_errors=ignore_errors)

    monkeypatch.setattr(background_job_manager, "submit_ephemeral", _spy_eph)

    # task_notify
    task_notify.notify_drama_task_added_async(999999)
    # dl2 router cooldown & auth alert
    dl2_router._dispatch_dl2_auth_alert_async(888, "acc888", "189", "401")
    # dl2_prewarm.schedule_next_episode_prewarm
    monkeypatch.delenv("XXM_TESTING", raising=False)
    monkeypatch.setattr(dl2_prewarm, "is_dl2_enabled", lambda: True)
    monkeypatch.setattr(dl2_prewarm, "is_dl2_prewarm_enabled", lambda: True)
    dl2_prewarm.schedule_next_episode_prewarm(drive_key="189", clean_path="Movies/Ep1.mkv", account_id=888)
    # wecom_agent
    monkeypatch.setattr(
        wecom_agent,
        "load_wecom_agent_config",
        lambda _db: {
            "enabled": True,
            "token": "tok",
            "encoding_aes_key": "A" * 43,
            "corp_id": "ww1",
            "allow_all_users": True,
            "allowed_users": [],
        },
    )
    monkeypatch.setattr(wecom_agent, "verify_wecom_signature", lambda *a: True)
    monkeypatch.setattr(
        wecom_agent,
        "decrypt_wecom_message",
        lambda *a: "<xml><MsgType><![CDATA[text]]></MsgType><FromUserName><![CDATA[u1]]></FromUserName><Content><![CDATA[hi]]></Content><MsgId>m3_msg_1</MsgId><CreateTime>1700000000</CreateTime></xml>",
    )
    monkeypatch.setattr(wecom_agent, "_process_wecom_text_background", lambda *a: None)
    monkeypatch.setattr(wecom_agent, "_mark_msg_seen", lambda _id: False)
    monkeypatch.setattr(wecom_agent, "_record_wecom_callback", lambda **kw: None)
    wecom_agent.handle_wecom_callback_post(
        MagicMock(),
        msg_signature="sig",
        timestamp="1700000000",
        nonce="1",
        body_xml="<xml><Encrypt><![CDATA[enc]]></Encrypt></xml>",
        sync_for_test=False,
    )

    assert "notify-sub-added-999999" in eph_names
    assert "dl2-auth-alert-888" in eph_names
    assert "dl2-next-ep-prewarm" in eph_names
    assert "wecom-agent-m3_msg_1" in eph_names


def test_m3_migrated_modules_have_zero_raw_thread_or_module_executor():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    migrated_rel_paths = [
        "services/cache_freshness_coordinator.py",
        "services/drive_account_signin_jobs.py",
        "services/sync_task_triggers.py",
        "services/library_repair/jobs_store.py",
        "services/telegram_capture.py",
        "services/library_migrate.py",
        "services/dl302_strm_parts/preview.py",
        "services/dl302_strm_parts/jobs.py",
        "services/native_cas.py",
        "services/dl2_redirect_parts/router.py",
        "services/notifications/task_notify.py",
        "services/notifications/legacy_notify.py",
        "services/wecom_agent.py",
        "services/telegram_bot/handlers.py",
        "services/telegram_bot/handlers_ai.py",
        "services/monitor_organize/internal_hook.py",
        "services/drive_account_lsdir_scan.py",
    ]
    for rel in migrated_rel_paths:
        tree = ast.parse((app_dir / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
                assert name not in {"Thread", "ThreadPoolExecutor"}, f"Unexpected {name}(...) in {rel}:{node.lineno}"


# ---------------------------------------------------------------------------
# 5. Queued Cancellation Cleanup & BackgroundJobExecutorProxy Future Resolution
# ---------------------------------------------------------------------------


def test_queued_on_cancel_callbacks_run_outside_lock_and_resolve_proxy_futures():
    mgr = BackgroundJobManager(max_workers=2)
    blocker_entered = threading.Event()
    blocker_release = threading.Event()
    cleanup_events: list[str] = []

    try:
        # Fill namespace slot (max_concurrency=1) so subsequent jobs stay queued
        mgr.submit(
            "q_ns",
            lambda _c: (blocker_entered.set(), blocker_release.wait(timeout=3.0)),
            name="blocker",
            max_concurrency=1,
        )
        assert _wait_until(blocker_entered.is_set, timeout=2.0)

        # 1) Direct cancel() on queued job runs on_cancel outside mgr._lock (mgr.stats() must not deadlock)
        def _cb_cancel() -> None:
            _ = mgr.stats()
            cleanup_events.append("cancelled_one")

        j_cancel = mgr.submit(
            "q_ns",
            lambda _c: None,
            name="q_cancel",
            max_concurrency=1,
            on_cancel=_cb_cancel,
        )
        # 2) Pre-set cancel_event on queued job popped during pump
        preset_ev = threading.Event()
        preset_ev.set()
        mgr.submit(
            "q_ns",
            lambda _c: None,
            name="q_preset",
            max_concurrency=1,
            cancel_event=preset_ev,
            on_cancel=lambda: cleanup_events.append("preset_one"),
        )
        # 3) BackgroundJobExecutorProxy queued job -> fut resolves on cancel()
        proxy = BackgroundJobExecutorProxy("q_ns", max_workers=1, manager=mgr)
        fut_cancel = proxy.submit(lambda: "never")
        assert fut_cancel.done() is False

        # Cancel j_cancel explicitly
        mgr.cancel("q_ns", j_cancel["job_id"])
        assert cleanup_events == ["cancelled_one"]

        # Cancel proxy job via manager
        proxy_jobs = [j for j in mgr.list_jobs("q_ns", limit=10) if j["status"] == "queued"]
        for pj in proxy_jobs:
            if pj["name"].startswith("q_ns:"):
                mgr.cancel("q_ns", pj["job_id"])
        assert fut_cancel.done() is True
        assert fut_cancel.cancelled() is True

        # 4) Another proxy job cancelled on shutdown() + callback exception does not break shutdown
        fut_sd = proxy.submit(lambda: "never_sd")
        mgr.submit(
            "q_ns",
            lambda _c: None,
            name="q_boom_cb",
            max_concurrency=1,
            on_cancel=lambda: (_ for _ in ()).throw(RuntimeError("cb_boom")),
        )
        blocker_release.set()
    finally:
        mgr.shutdown(wait_seconds=3.0)

    assert "preset_one" in cleanup_events
    assert fut_sd.done() is True
    assert fut_sd.cancelled() is True


def test_queued_cancellation_cleanup_across_tier1_and_tier2_callers(db_session, tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from app.models.operation_log import OperationLog
    from app.services import dl302_strm

    monkeypatch.setattr(
        library_migrate,
        "SessionLocal",
        sessionmaker(bind=db_session.get_bind(), autocommit=False, autoflush=False),
    )

    # 1) strm_sync: queued job cancelled -> _active_strm_sync_keys released & _STRM_SYNC_JOBS marked cancelled
    root_dir = str(tmp_path / "strm_q_cancel")
    cfg = {
        "strm_enabled": True,
        "strm_root_dir": root_dir,
        "strm_prefix_url": "http://127.0.0.1:5116",
    }
    lock_key = dl302_strm._strm_root_lock_key(root_dir)
    monkeypatch.setattr(dl302_strm, "load_effective_strm_config", lambda _db: cfg)
    monkeypatch.setattr(dl302_strm, "ensure_strm_prefix_url", lambda _db, _req, persist_if_empty=True: cfg["strm_prefix_url"])
    monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda _db: [])

    s_enter = threading.Event()
    s_rel = threading.Event()
    blocker_s = background_job_manager.submit(
        "strm_sync",
        lambda _c: (s_enter.set(), s_rel.wait(timeout=3.0)),
        name="strm_blocker_1",
        max_concurrency=2,
    )
    blocker_s2 = background_job_manager.submit(
        "strm_sync",
        lambda _c: (s_enter.set(), s_rel.wait(timeout=3.0)),
        name="strm_blocker_2",
        max_concurrency=2,
    )
    assert _wait_until(s_enter.is_set, timeout=2.0)

    res_strm = strm_jobs.submit_strm_sync_job(db_session, mode="incremental", refresh_first=False)
    assert res_strm["ok"] is True
    strm_jid = res_strm["job_id"]
    with dl302_strm._strm_sync_guard_lock:
        assert lock_key in dl302_strm._active_strm_sync_keys
    background_job_manager.cancel("strm_sync", strm_jid)
    with dl302_strm._strm_sync_guard_lock:
        assert lock_key not in dl302_strm._active_strm_sync_keys
    s_snap = strm_jobs.get_strm_sync_job(strm_jid)
    assert s_snap["status"] == "cancelled"
    assert s_snap["finished"] is True
    assert s_snap["finished_at"] is not None
    s_rel.set()
    background_job_manager.wait_for_job("strm_sync", blocker_s["job_id"], timeout=3.0)
    background_job_manager.wait_for_job("strm_sync", blocker_s2["job_id"], timeout=3.0)

    # 2) library_repair: queued job cancelled -> _REPAIR_JOBS marked cancelled & finished=True
    r_enter = threading.Event()
    r_rel = threading.Event()
    rb1 = background_job_manager.submit(
        "library_repair",
        lambda _c: (r_enter.set(), r_rel.wait(timeout=3.0)),
        name="rep_blocker_1",
        max_concurrency=2,
    )
    rb2 = background_job_manager.submit(
        "library_repair",
        lambda _c: (r_enter.set(), r_rel.wait(timeout=3.0)),
        name="rep_blocker_2",
        max_concurrency=2,
    )
    assert _wait_until(r_enter.is_set, timeout=2.0)
    rep_res = repair_jobs_store.submit_library_repair_preview_job(
        root="/媒体库/排队取消测试", do_rename=True, do_move=False
    )
    rep_jid = rep_res["job_id"]
    background_job_manager.cancel("library_repair", rep_jid)
    rep_snap = repair_jobs_store.get_library_repair_job(rep_jid)
    assert rep_snap["status"] == "cancelled"
    assert rep_snap["finished"] is True
    assert rep_snap["finished_at"] is not None
    r_rel.set()
    background_job_manager.wait_for_job("library_repair", rb1["job_id"], timeout=3.0)
    background_job_manager.wait_for_job("library_repair", rb2["job_id"], timeout=3.0)

    # 3) telegram_capture: queued job cancelled -> _TG_PENDING_TASK_IDS discarded
    tg_enter = threading.Event()
    tg_rel = threading.Event()
    tgb = background_job_manager.submit(
        "tg_share_capture",
        lambda _c: (tg_enter.set(), tg_rel.wait(timeout=3.0)),
        name="tg_blocker",
        max_concurrency=1,
    )
    assert _wait_until(tg_enter.is_set, timeout=2.0)
    test_tid = 998877
    assert telegram_capture._run_share_task_async(test_tid) is True
    with telegram_capture._TG_QUEUE_LOCK:
        assert test_tid in telegram_capture._TG_PENDING_TASK_IDS
    queued_tg = [
        j for j in background_job_manager.list_jobs("tg_share_capture", limit=10)
        if j["dedup_key"] == f"tg_share:{test_tid}" and j["status"] == "queued"
    ]
    assert len(queued_tg) == 1
    background_job_manager.cancel("tg_share_capture", queued_tg[0]["job_id"])
    with telegram_capture._TG_QUEUE_LOCK:
        assert test_tid not in telegram_capture._TG_PENDING_TASK_IDS
    tg_rel.set()
    background_job_manager.wait_for_job("tg_share_capture", tgb["job_id"], timeout=3.0)

    # 4) dl302_strm_parts/preview: queued job cancelled -> _preview_diff_running reset to False
    p_enter = threading.Event()
    p_rel = threading.Event()
    pb = background_job_manager.submit(
        "strm_preview_bg",
        lambda _c: (p_enter.set(), p_rel.wait(timeout=3.0)),
        name="prev_blocker",
        max_concurrency=1,
    )
    assert _wait_until(p_enter.is_set, timeout=2.0)
    strm_preview._invalidate_preview_diff_cache()
    with strm_preview._preview_diff_lock:
        strm_preview._preview_diff_running = False
    _summary, computing = strm_preview._get_preview_diff_summary("http://127.0.0.1:5116", spawn_bg=True)
    assert computing is True
    queued_prev = [
        j for j in background_job_manager.list_jobs("strm_preview_bg", limit=10)
        if j["dedup_key"] == "strm_preview_diff" and j["status"] == "queued"
    ]
    assert len(queued_prev) == 1
    background_job_manager.cancel("strm_preview_bg", queued_prev[0]["job_id"])
    with strm_preview._preview_diff_lock:
        assert strm_preview._preview_diff_running is False
    p_rel.set()
    background_job_manager.wait_for_job("strm_preview_bg", pb["job_id"], timeout=3.0)

    # 5) library_migrate: queued job cancelled -> _NATIVE_CANCEL_EVENTS popped & OperationLog cancelled
    m_enter = threading.Event()
    m_rel = threading.Event()
    mb1 = background_job_manager.submit(
        "library_migrate",
        lambda _c: (m_enter.set(), m_rel.wait(timeout=3.0)),
        name="mig_blocker_1",
        max_concurrency=2,
    )
    mb2 = background_job_manager.submit(
        "library_migrate",
        lambda _c: (m_enter.set(), m_rel.wait(timeout=3.0)),
        name="mig_blocker_2",
        max_concurrency=2,
    )
    assert _wait_until(m_enter.is_set, timeout=2.0)
    monkeypatch.setattr(
        library_migrate,
        "preflight",
        lambda *a, **kw: {
            "ok": True,
            "allowed": True,
            "scope": "work",
            "src_account": "src_qc",
            "dst_account": "dst_qc",
            "src_path": "/Movies/QC",
            "dst_path": "/Movies/QC",
            "src_files": 1,
            "src_bytes": 10,
        },
    )
    db_session.add_all(
        [
            DriveAccount(name="src_qc", drive_type="quark", cookie="c=1", enabled=True),
            DriveAccount(name="dst_qc", drive_type="cloud189", cookie="c=1", enabled=True),
        ]
    )
    db_session.commit()
    monkeypatch.setattr(library_migrate, "resolve_write_adapter", lambda _db, n: (MagicMock(), n))
    monkeypatch.setattr(library_migrate, "_collect", lambda *a, **kw: ([{"rel": "a.mkv", "size": 10, "fid": "f1"}], 10))
    mig_res = library_migrate.submit(
        db_session,
        work_path="/Movies/QC",
        src_account_name="src_qc",
        dst_account_name="dst_qc",
        transfer_backend="native",
        dry_run=False,
    )
    mig_id = int(mig_res["job_id"])
    with library_migrate._NATIVE_LOCK:
        assert mig_id in library_migrate._NATIVE_CANCEL_EVENTS
    background_job_manager.cancel("library_migrate", f"migrate_{mig_id}")
    with library_migrate._NATIVE_LOCK:
        assert mig_id not in library_migrate._NATIVE_CANCEL_EVENTS
    db_session.expire_all()
    op_row = db_session.get(OperationLog, mig_id)
    assert op_row is not None
    assert op_row.status == "cancelled"
    assert op_row.finished_at is not None
    m_rel.set()
    background_job_manager.wait_for_job("library_migrate", mb1["job_id"], timeout=3.0)
    background_job_manager.wait_for_job("library_migrate", mb2["job_id"], timeout=3.0)
