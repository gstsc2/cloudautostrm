"""Batch B 统一后台异步作业引擎 BackgroundJobManager 及试点迁移测试。

覆盖：
- namespace 级并发限流（max_concurrency=1 串行，跨 namespace 并行）；
- dedup_key 幂等去重（在途复返回同一 job_id，完成后允许重新提交）；
- cancel() 取消令牌（queued 立即取消不执行体、running 协作取消）；
- 异常收敛到 status="failed" + error（不静默吞错）；
- task_heartbeat 联动（运行中可见，完成后自动注销）；
- 有界保留淘汰（不淘汰在途任务）；
- stats() 统计与 shutdown(wait_seconds=...) 优雅停机；
- 试点 2（monitor_organize/renumber）异步任务提交/状态查询/防重 409/404/协作取消。
"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest

from app.core.errors import ApiError
from app.services import task_heartbeat
from app.services.background_jobs import BackgroundJobManager, JobContext
from app.services.monitor_organize import renumber as renumber_svc


def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_b1_namespace_concurrency_isolation_and_serialization():
    mgr = BackgroundJobManager(max_workers=4, max_retained_per_namespace=10)
    try:
        active_ns_a = 0
        peak_ns_a = 0
        active_total = 0
        peak_total = 0
        lock = threading.Lock()
        gate_a = threading.Event()
        started_a1 = threading.Event()
        started_b1 = threading.Event()

        def _work_a(ctx: JobContext):
            nonlocal active_ns_a, peak_ns_a, active_total, peak_total
            with lock:
                active_ns_a += 1
                peak_ns_a = max(peak_ns_a, active_ns_a)
                active_total += 1
                peak_total = max(peak_total, active_total)
            started_a1.set()
            gate_a.wait(timeout=3.0)
            with lock:
                active_ns_a -= 1
                active_total -= 1
            return {"ok": True}

        def _work_b(ctx: JobContext):
            nonlocal active_total, peak_total
            with lock:
                active_total += 1
                peak_total = max(peak_total, active_total)
            started_b1.set()
            gate_a.wait(timeout=3.0)
            with lock:
                active_total -= 1
            return {"ok": True}

        j1 = mgr.submit("ns_serial", _work_a, name="a1", max_concurrency=1)
        assert _wait_until(started_a1.is_set, timeout=2.0)
        j2 = mgr.submit("ns_serial", _work_a, name="a2", max_concurrency=1)
        j3 = mgr.submit("ns_other", _work_b, name="b1", max_concurrency=1)

        # 不同 namespace 可并行进入 running
        assert _wait_until(started_b1.is_set, timeout=2.0)
        # 同 namespace 第二个任务仍在排队
        snap2 = mgr.get("ns_serial", j2["job_id"])
        assert snap2 is not None and snap2["status"] == "queued"

        st = mgr.stats()
        assert st["running_total"] >= 2
        assert st["queued_total"] >= 1
        assert st["namespaces"]["ns_serial"]["max_concurrency"] == 1

        gate_a.set()
        assert _wait_until(
            lambda: all(
                (mgr.get(ns, jid) or {}).get("finished")
                for ns, jid in (("ns_serial", j1["job_id"]), ("ns_serial", j2["job_id"]), ("ns_other", j3["job_id"]))
            ),
            timeout=3.0,
        )
        assert peak_ns_a == 1
        assert peak_total >= 2
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_b1_dedup_key_idempotency():
    mgr = BackgroundJobManager(max_workers=2)
    try:
        release = threading.Event()
        entered = threading.Event()

        def _slow(ctx: JobContext):
            entered.set()
            release.wait(timeout=3.0)
            return "done"

        first = mgr.submit("dedup_ns", _slow, name="job1", dedup_key="acct:root", max_concurrency=1)
        assert _wait_until(entered.is_set, timeout=2.0)

        # 同 namespace + dedup_key 复用同一在途 job_id
        dup = mgr.submit("dedup_ns", _slow, name="job1-dup", dedup_key="acct:root", max_concurrency=1)
        assert dup["job_id"] == first["job_id"]

        # 不同 dedup_key 创建新作业
        other = mgr.submit("dedup_ns", lambda ctx: "ok", name="job2", dedup_key="acct:other", max_concurrency=1)
        assert other["job_id"] != first["job_id"]

        release.set()
        assert _wait_until(lambda: (mgr.get("dedup_ns", first["job_id"]) or {}).get("finished"), timeout=3.0)

        # 完成后可重新提交新作业
        fresh = mgr.submit("dedup_ns", lambda ctx: "ok2", name="job3", dedup_key="acct:root", max_concurrency=1, sync=True)
        assert fresh["job_id"] != first["job_id"]
        assert fresh["status"] == "completed"
        assert fresh["result"] == "ok2"
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_b1_cancel_queued_and_running_jobs():
    mgr = BackgroundJobManager(max_workers=2)
    try:
        entered = threading.Event()
        queued_executed = threading.Event()

        def _running_worker(ctx: JobContext):
            entered.set()
            while not ctx.cancelled:
                time.sleep(0.02)
            return {"stopped": True}

        def _queued_worker(ctx: JobContext):
            queued_executed.set()
            return {"should_not_run": True}

        j_run = mgr.submit("cancel_ns", _running_worker, name="runner", max_concurrency=1)
        assert _wait_until(entered.is_set, timeout=2.0)

        j_queued = mgr.submit("cancel_ns", _queued_worker, name="queued_one", max_concurrency=1)
        # 取消排队中作业：立刻变 cancelled 且绝不执行函数体
        c_queued = mgr.cancel("cancel_ns", j_queued["job_id"], message="用户取消排队")
        assert c_queued is not None
        assert c_queued["status"] == "cancelled"
        assert c_queued["finished"] is True
        assert c_queued["message"] == "用户取消排队"

        # 取消运行中作业：设置 cancel_event，协作退出后状态为 cancelled
        c_run = mgr.cancel("cancel_ns", j_run["job_id"], message="正在停止")
        assert c_run is not None
        assert c_run["cancel_requested"] is True
        assert _wait_until(lambda: (mgr.get("cancel_ns", j_run["job_id"]) or {}).get("finished"), timeout=3.0)
        final_run = mgr.get("cancel_ns", j_run["job_id"])
        assert final_run is not None
        assert final_run["status"] == "cancelled"
        assert final_run["result"] == {"stopped": True}
        assert not queued_executed.is_set()
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_b1_unhandled_exception_and_heartbeat_and_retention():
    mgr = BackgroundJobManager(max_workers=2, max_retained_per_namespace=3)
    try:
        # 1. 未捕获异常收敛到 failed + error，不静默吞错
        failed_snap = mgr.submit(
            "err_ns",
            lambda ctx: (_ for _ in ()).throw(ValueError("bad input 42")),
            name="failing_job",
            sync=True,
        )
        assert failed_snap["status"] == "failed"
        assert failed_snap["finished"] is True
        assert "bad input 42" in str(failed_snap["error"])

        # 2. task_heartbeat 联动：运行期可见，完成后注销
        entered = threading.Event()
        release = threading.Event()
        seen_in_heartbeat = False

        def _hb_job(ctx: JobContext):
            nonlocal seen_in_heartbeat
            ctx.update(stage="working", done=1, total=2, message="halfway")
            active_ids = {item["task_id"] for item in task_heartbeat.snapshot_active_tasks()["tasks"]}
            seen_in_heartbeat = f"hb_ns:{ctx.job_id}" in active_ids
            entered.set()
            release.wait(timeout=3.0)
            return "hb_done"

        hb_job = mgr.submit("hb_ns", _hb_job, name="hb_check", max_concurrency=1)
        assert _wait_until(entered.is_set, timeout=2.0)
        assert seen_in_heartbeat is True
        release.set()
        assert _wait_until(lambda: (mgr.get("hb_ns", hb_job["job_id"]) or {}).get("finished"), timeout=3.0)
        after_ids = {item["task_id"] for item in task_heartbeat.snapshot_active_tasks()["tasks"]}
        assert f"hb_ns:{hb_job['job_id']}" not in after_ids

        # 3. 有界保留淘汰：提交 6 个已完成作业，仅保留最近 3 条
        created_ids = []
        for idx in range(6):
            snap = mgr.submit("prune_ns", lambda ctx, i=idx: i, name=f"p{idx}", sync=True)
            created_ids.append(snap["job_id"])
        retained = mgr.list_jobs("prune_ns", limit=20)
        assert len(retained) == 3
        assert [r["job_id"] for r in retained] == list(reversed(created_ids[-3:]))
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_b1_shutdown_cancels_running_and_rejects_new_submissions():
    mgr = BackgroundJobManager(max_workers=2)
    entered = threading.Event()
    saw_cancel = threading.Event()

    def _wait_cancel(ctx: JobContext):
        entered.set()
        while not ctx.cancelled:
            time.sleep(0.02)
        saw_cancel.set()

    mgr.submit("sd_ns", _wait_cancel, name="long_job", max_concurrency=1)
    assert _wait_until(entered.is_set, timeout=2.0)

    mgr.shutdown(wait_seconds=2.0)
    assert saw_cancel.is_set()
    assert mgr.stats()["shutdown"] is True

    with pytest.raises(RuntimeError, match="正在关闭"):
        mgr.submit("sd_ns", lambda ctx: None, name="after_shutdown")


# ---------------------------------------------------------------------------
# B3 试点 2: monitor_organize/renumber 迁移至 BackgroundJobManager 回归校验
# ---------------------------------------------------------------------------

def test_b3_renumber_pilot_lifecycle_conflict_and_cancel():
    entered = threading.Event()
    release = threading.Event()

    def _fake_renumber(db, *, root, account_name, dry_run, strategy, extra_policy, progress_cb=None, cancel_event=None, **kwargs):
        if progress_cb:
            progress_cb({"stage": "scan", "done": 1, "total": 2, "current_file": f"{root}/ep1.mkv", "message": "扫描中"})
        entered.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not release.is_set():
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "ok": True,
                    "root": root,
                    "account_name": account_name or "default_acct",
                    "strategy": strategy,
                    "extra_policy": extra_policy,
                    "dry_run": dry_run,
                    "dirs_scanned": 1,
                    "files_seen": 2,
                    "changed": 0,
                    "moved_to_specials": 0,
                    "excluded": 0,
                    "skipped": 0,
                    "failed": 0,
                    "cancelled": True,
                    "items": [],
                }
            time.sleep(0.02)
        return {
            "ok": True,
            "root": root,
            "account_name": account_name or "default_acct",
            "strategy": strategy,
            "extra_policy": extra_policy,
            "dry_run": dry_run,
            "dirs_scanned": 2,
            "files_seen": 4,
            "changed": 3,
            "moved_to_specials": 1,
            "excluded": 1,
            "skipped": 0,
            "failed": 0,
            "cancelled": False,
            "items": [],
        }

    with patch.object(renumber_svc, "renumber_variety", side_effect=_fake_renumber):
        submitted = renumber_svc.submit_renumber_job(
            root="/综艺/测试节目A",
            account_name="acct_test",
            dry_run=True,
            strategy="slot",
            extra_policy="season00",
        )
        assert submitted["ok"] is True
        assert submitted["async"] is True
        assert submitted["status"] == "running"
        assert submitted["extra_policy"] == "season00"
        job_id = submitted["job_id"]

        assert _wait_until(entered.is_set, timeout=2.0)

        # 状态查询能看到活跃任务
        state = renumber_svc.get_renumber_state()
        assert state["running"] is True
        assert any(j["job_id"] == job_id for j in state["active_jobs"])

        # 同目录 + 同账号并发提交触发 409 MONITOR_RENUMBER_BUSY
        with pytest.raises(ApiError) as exc_info:
            renumber_svc.submit_renumber_job(
                root="/综艺/测试节目A",
                account_name="acct_test",
                dry_run=True,
                strategy="slot",
            )
        assert exc_info.value.code == "MONITOR_RENUMBER_BUSY"

        # 放行完成并核对结果契约
        release.set()
        assert _wait_until(lambda: renumber_svc.get_renumber_job(job_id)["finished"], timeout=3.0)
        done_job = renumber_svc.get_renumber_job(job_id)
        assert done_job["status"] == "success"
        assert done_job["changed"] == 3
        assert done_job["moved_to_specials"] == 1
        assert done_job["excluded"] == 1
        assert done_job["result"]["changed"] == 3

        # 协作取消路径
        entered.clear()
        release.clear()
        job2 = renumber_svc.submit_renumber_job(
            root="/综艺/测试节目B",
            account_name="acct_test",
            dry_run=True,
            strategy="sequential",
        )
        assert _wait_until(entered.is_set, timeout=2.0)
        cancelling = renumber_svc.cancel_renumber_job(job2["job_id"])
        assert cancelling["cancel_requested"] is True
        assert _wait_until(lambda: renumber_svc.get_renumber_job(job2["job_id"])["finished"], timeout=3.0)
        done2 = renumber_svc.get_renumber_job(job2["job_id"])
        assert done2["status"] == "cancelled"
        assert done2["cancelled"] is True

    # 不存在的 job_id 报 404 MONITOR_RENUMBER_JOB_NOT_FOUND
    with pytest.raises(ApiError) as not_found_exc:
        renumber_svc.get_renumber_job("nonexistent-job-id")
    assert not_found_exc.value.code == "MONITOR_RENUMBER_JOB_NOT_FOUND"


# ---------------------------------------------------------------------------
# 审计回归：Major-2 / Major-3 / Major-4
# ---------------------------------------------------------------------------

def test_audit_major2_queued_jobs_never_starve_global_thread_pool():
    """慢 namespace 积压超过 max_workers 个排队作业时，绝不占满全局线程池导致其他 namespace 饥饿。"""
    mgr = BackgroundJobManager(max_workers=2, max_retained_per_namespace=20)
    try:
        entered_slow = threading.Event()
        release_slow = threading.Event()

        def _slow(ctx: JobContext):
            entered_slow.set()
            release_slow.wait(timeout=5.0)
            return "slow_done"

        # max_workers=2，但向 ns_slow 投递 6 个作业（max_concurrency=1）
        mgr.submit("ns_slow", _slow, name="slow-0", max_concurrency=1)
        assert _wait_until(entered_slow.is_set, timeout=2.0)
        queued_ids = []
        for idx in range(1, 6):
            snap = mgr.submit("ns_slow", lambda ctx, i=idx: f"slow-{i}", name=f"slow-{idx}", max_concurrency=1)
            queued_ids.append(snap["job_id"])

        # 此时全局池仍有空闲线程，ns_fast 必须能立刻执行并完成（不发生饥饿）
        fast_snap = mgr.submit("ns_fast", lambda ctx: "fast_ok", name="fast-1", max_concurrency=1)
        assert _wait_until(
            lambda: (mgr.get("ns_fast", fast_snap["job_id"]) or {}).get("status") == "completed",
            timeout=1.5,
        )
        assert (mgr.get("ns_fast", fast_snap["job_id"]) or {}).get("result") == "fast_ok"

        # 取消中间一个排队作业，然后放行，确认队列泵跳过已取消项并跑完剩余项
        mgr.cancel("ns_slow", queued_ids[1], message="skip middle")
        release_slow.set()
        assert _wait_until(
            lambda: all((mgr.get("ns_slow", jid) or {}).get("finished") for jid in queued_ids),
            timeout=3.0,
        )
        assert (mgr.get("ns_slow", queued_ids[1]) or {}).get("status") == "cancelled"
        assert (mgr.get("ns_slow", queued_ids[-1]) or {}).get("status") == "completed"
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_audit_major2_cancel_before_worker_start_no_toctou_and_no_slot_leak():
    """排队态被 cancel() 后，即使工作线程随后拿到该记录也不得覆写为 running 或泄漏并发槽位。"""
    mgr = BackgroundJobManager(max_workers=2)
    try:
        ran_first = threading.Event()
        second_done = threading.Event()

        def _should_not_run(ctx: JobContext):
            ran_first.set()
            return "oops"

        # 构造一条已被 cancel 的 _PendingJob 直接走 _run_pending_job(slot_preacquired=True)
        store = mgr._ensure_namespace_locked("toctou_ns", max_concurrency=1)
        j1 = mgr.submit("toctou_ns", lambda ctx: "seed", name="seed", max_concurrency=1, sync=True)
        assert j1["status"] == "completed"

        # 模拟在入队且尚未运行前取消，随后提交第二条作业验证槽位正常释放
        block_ev = threading.Event()
        started_blocker = threading.Event()
        mgr.submit(
            "toctou_ns",
            lambda ctx: (started_blocker.set(), block_ev.wait(timeout=3.0)),
            name="blocker",
            max_concurrency=1,
        )
        assert _wait_until(started_blocker.is_set, timeout=2.0)

        cancelled_q = mgr.submit("toctou_ns", _should_not_run, name="to_cancel", max_concurrency=1)
        follow_q = mgr.submit("toctou_ns", lambda ctx: (second_done.set(), "ok")[1], name="follower", max_concurrency=1)

        c_snap = mgr.cancel("toctou_ns", cancelled_q["job_id"])
        assert c_snap is not None and c_snap["status"] == "cancelled" and c_snap["finished"] is True

        block_ev.set()
        assert _wait_until(second_done.is_set, timeout=2.0)
        assert not ran_first.is_set()
        assert (mgr.get("toctou_ns", cancelled_q["job_id"]) or {}).get("status") == "cancelled"
        assert (mgr.get("toctou_ns", follow_q["job_id"]) or {}).get("status") == "completed"
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_audit_major3_cancelled_oplog_status_stopped_and_selfcheck_markdown():
    """cancelled 作业写入 operation_logs 必须为 stopped（非 success），且自检报告必须明确标注未完成。"""
    from app.services.selfcheck.runner import render_selfcheck_markdown

    # 1. render_selfcheck_markdown 对 queued 阶段取消的自检不输出“自检完成但发现 0 项失败”
    md = render_selfcheck_markdown(
        {
            "job_id": "sc_cancel_1",
            "status": "cancelled",
            "started_at": "2026-12-03T00:00:00+00:00",
            "finished_at": "2026-12-03T00:00:01+00:00",
            "duration_ms": 1000,
            "progress": {"stage": "cancelled", "done": 0, "total": 10, "message": "作业在排队阶段已取消"},
            "summary": {"pass": 0, "warn": 0, "fail": 0, "skip": 0, "total": 0},
            "checks": [],
            "recommendations": [],
            "error": None,
        }
    )
    assert "自检未完成" in md
    assert "自检完成但发现 0 项失败" not in md

    # 2. BackgroundJobManager persist_oplog=True 取消时写入 status="stopped"
    mgr = BackgroundJobManager(max_workers=2)
    recorded_statuses: list[str] = []
    try:
        entered = threading.Event()

        def _wait_cancel(ctx: JobContext):
            entered.set()
            while not ctx.cancelled:
                time.sleep(0.02)
            return None

        with patch(
            "app.services.background_jobs.operation_logs.write_operation_log",
            side_effect=lambda *a, **kw: recorded_statuses.append(str(kw.get("status"))),
        ):
            job = mgr.submit("oplog_ns", _wait_cancel, name="cancellable", max_concurrency=1, persist_oplog=True)
            assert _wait_until(entered.is_set, timeout=2.0)
            mgr.cancel("oplog_ns", job["job_id"])
            assert _wait_until(lambda: (mgr.get("oplog_ns", job["job_id"]) or {}).get("finished"), timeout=3.0)
            # 等 oplog 回调落完
            assert _wait_until(lambda: len(recorded_statuses) >= 1, timeout=2.0)
        assert recorded_statuses == ["stopped"]
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_audit_major4_renumber_concurrent_submit_atomic_409():
    """8 线程并发提交同一 (account_name, root) 必须原子地仅 1 笔成功、其余 7 笔抛出 409 MONITOR_RENUMBER_BUSY。"""
    entered = threading.Event()
    release = threading.Event()

    def _blocking_renumber(db, *, root, account_name, dry_run, strategy, extra_policy, **kwargs):
        entered.set()
        release.wait(timeout=5.0)
        return {
            "ok": True,
            "root": root,
            "account_name": account_name,
            "strategy": strategy,
            "extra_policy": extra_policy,
            "dry_run": dry_run,
            "dirs_scanned": 1,
            "files_seen": 1,
            "changed": 0,
            "moved_to_specials": 0,
            "excluded": 0,
            "skipped": 1,
            "failed": 0,
            "cancelled": False,
            "items": [],
        }

    workers = 8
    barrier = threading.Barrier(workers)
    successes: list[str] = []
    conflicts: list[str] = []
    other_errors: list[Exception] = []
    res_lock = threading.Lock()

    def _call(idx: int) -> None:
        barrier.wait(timeout=5.0)
        try:
            snap = renumber_svc.submit_renumber_job(
                root="/综艺/并发原子409测试",
                account_name="acct_atomic_409",
                dry_run=(idx % 2 == 0),
                strategy="slot",
            )
            with res_lock:
                successes.append(snap["job_id"])
        except ApiError as exc:
            with res_lock:
                conflicts.append(exc.code)
        except Exception as exc:  # pragma: no cover
            with res_lock:
                other_errors.append(exc)

    with patch.object(renumber_svc, "renumber_variety", side_effect=_blocking_renumber):
        threads = [threading.Thread(target=_call, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        release.set()
        if successes:
            assert _wait_until(lambda: renumber_svc.get_renumber_job(successes[0])["finished"], timeout=5.0)

    assert other_errors == []
    assert len(successes) == 1
    assert len(conflicts) == workers - 1
    assert all(code == "MONITOR_RENUMBER_BUSY" for code in conflicts)
