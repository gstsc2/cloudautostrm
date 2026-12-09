"""v2.60.0 Stage 2-R3 回归测试：R3-1~R3-5 五处二阶 Major 与 4 处顺手收口。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import get_db
from app.extensions.runtime.monitor_organize_scheduler import apply_monitor_organize_jobs, job_id_for
from app.extensions.runtime.task_scheduler import TaskSchedulerManager
from app.main import app
from app.models.monitor_source import MonitorSource
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.services import dl2_redirect, dl2_reverse_proxy, playback_accel, playback_sync
from app.services.background_jobs import BackgroundJobManager
from app.services.startup_sequencer import StartupSequencer, StartupStep


def _make_isolated_db(tmp_path: Path, name: str = "r3_test.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


def _start_http_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, str]:
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def test_r3_1_startup_sequencer_reentrant_start_and_queued_cancel() -> None:
    """[R3-1] 运行中重复 start() 绝不自锁；queued 状态取消由 _on_cancel 置位 _done_event，0ms 返回。"""
    mgr = BackgroundJobManager(max_workers=1)
    gate = threading.Event()
    try:
        # 1) 运行中再次调用 start()（验证 RLock + _status_locked 零死锁）
        seq = StartupSequencer(job_manager=mgr)
        seq.start([StartupStep(name="slow_w1", wave=1, delay_seconds=10.0, fn=lambda: None)])

        reentrant_result: dict[str, Any] = {}
        done_reenter = threading.Event()

        def _call_start_again() -> None:
            reentrant_result["st"] = seq.start([StartupStep(name="ignored", wave=1, delay_seconds=0.0, fn=lambda: None)])
            done_reenter.set()

        t = threading.Thread(target=_call_start_again, daemon=True)
        t.start()
        assert done_reenter.wait(timeout=1.0), "reentrant start() deadlocked!"
        assert reentrant_result["st"]["running"] is True
        seq.stop(wait_seconds=1.0)
        assert mgr.wait_idle(timeout_seconds=2.0)

        # 2) 唯一 worker 被占用，使 StartupSequencer 停留在 queued 状态；取消后 stop() 0ms 立即返回
        blocker_started = threading.Event()

        def _block_worker(_ctx: Any) -> None:
            blocker_started.set()
            gate.wait(timeout=5.0)

        mgr.submit("manual", _block_worker, name="blocker", max_concurrency=1, persist_oplog=False)
        assert blocker_started.wait(timeout=1.0)

        queued_ran = {"flag": False}
        seq_q = StartupSequencer(job_manager=mgr)
        seq_q.start([StartupStep(name="queued_step", wave=1, delay_seconds=0.0, fn=lambda: queued_ran.__setitem__("flag", True))])
        t0 = time.monotonic()
        seq_q.stop(wait_seconds=2.5)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"queued cancel took too long: {elapsed:.3f}s"
        assert queued_ran["flag"] is False
    finally:
        gate.set()
        mgr.shutdown(wait_seconds=2.0)


def test_r3_2_apscheduler_interval_triggers_preserve_long_interval_and_jitter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[R3-2] 长间隔 IntervalTrigger 不得被拉前到 T+20s，仅 <20s 推迟首发；jitter 直接挂在 trigger 上生效。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "r3_sched.db")
    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    sched.start()
    try:
        mgr = TaskSchedulerManager()
        mgr.scheduler = sched

        now_utc = datetime.now(timezone.utc)

        # 1) 静态库 6h 探针：start_date ~ 6h 后，且 trigger.jitter == 45
        mgr.apply_static_library_probe_job({"enabled": True, "interval_minutes": 360})
        probe_job = sched.get_job("static_library_mtime_probe")
        assert probe_job is not None
        assert isinstance(probe_job.trigger, IntervalTrigger)
        assert probe_job.trigger.jitter == 45
        probe_delta_s = (probe_job.trigger.start_date.astimezone(timezone.utc) - now_utc).total_seconds()
        assert probe_delta_s > 3000, f"6h probe pulled forward to +{probe_delta_s:.1f}s"

        # 2) 115 2m 增量轮询：start_date ~ 120s 后，且 trigger.jitter == 20
        mgr._apply_115_life_delta_job()
        life_job = sched.get_job("life_delta_115_poll")
        assert life_job is not None
        assert isinstance(life_job.trigger, IntervalTrigger)
        assert life_job.trigger.jitter == 20
        life_delta_s = (life_job.trigger.start_date.astimezone(timezone.utc) - now_utc).total_seconds()
        assert life_delta_s > 90, f"2m 115 job pulled forward to +{life_delta_s:.1f}s"

        # 3) 监控整理：长间隔（120s）保持 ~120s；短间隔（10s < 20s）推迟到 ~20s
        with SessionCls() as db:
            src_long = MonitorSource(
                name="long_src",
                source_type="local",
                account_name="",
                dir_path="/tmp/long",
                poll_seconds=120,
                enabled=True,
            )
            src_short = MonitorSource(
                name="short_src",
                source_type="local",
                account_name="",
                dir_path="/tmp/short",
                poll_seconds=10,
                enabled=True,
            )
            db.add_all([src_long, src_short])
            db.commit()
            long_id, short_id = int(src_long.id), int(src_short.id)

        monkeypatch.setattr("app.extensions.runtime.monitor_organize_scheduler.SessionLocal", SessionCls)
        apply_monitor_organize_jobs(sched)

        j_long = sched.get_job(job_id_for(long_id))
        j_short = sched.get_job(job_id_for(short_id))
        assert j_long is not None and j_short is not None
        long_delta_s = (j_long.trigger.start_date.astimezone(timezone.utc) - now_utc).total_seconds()
        short_delta_s = (j_short.trigger.start_date.astimezone(timezone.utc) - now_utc).total_seconds()
        assert long_delta_s > 90, f"120s monitor source pulled forward to +{long_delta_s:.1f}s"
        assert 15.0 <= short_delta_s <= 26.0, f"10s monitor source should defer ~20s, got +{short_delta_s:.1f}s"
    finally:
        sched.shutdown(wait=False)
        engine.dispose()


def test_r3_3_accel_config_save_never_restarts_reverse_proxy_or_wipes_302(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[R3-3] 保存片头加速配置：单进程不反向清刚写缓存、双进程仅轻量 accel_only 失效，Watcher 不误重启 :8097。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "r3_accel.db")
    try:
        with SessionCls() as db:
            role = Role(name="r3_accel_role", description="r3")
            db.add(role)
            db.flush()
            for code in (TASK_READ, TASK_WRITE):
                perm = db.query(Permission).filter(Permission.code == code).first()
                if perm is None:
                    perm = Permission(code=code, name=code)
                    db.add(perm)
                    db.flush()
                role.permissions.append(perm)
            user = User(username="r3_admin", email="r3_admin@local.test", hashed_password="x", is_active=True)
            user.roles.append(role)
            db.add(user)
            db.commit()
            token = create_access_token(subject=str(user.id), permissions=[TASK_READ, TASK_WRITE])

        def _override_db():
            with SessionCls() as s:
                yield s

        app.dependency_overrides[get_db] = _override_db
        try:
            tc = TestClient(app)

            # 1) 单进程模式：put_accel_config 保留刚写入的内存缓存，不触发反向清空与反代重载
            monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: False)
            inv_calls: list[dict[str, Any]] = []
            monkeypatch.setattr(
                playback_sync,
                "apply_local_playback_invalidation",
                lambda **kw: inv_calls.append(kw) or {"ok": True},
            )
            resp = tc.put(
                "/api/playback/accel-config",
                json={"head_cache_enabled": True, "head_cache_mb_per_file": 16},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            assert inv_calls == []
            assert playback_accel._CONFIG_CACHE_VAL is not None
            assert playback_accel._CONFIG_CACHE_VAL["head_cache_mb_per_file"] == 16

            # 2) 双进程模式：put_accel_config 仅 POST {"accel_only": True} 至 :8001/api/dl2/internal/sync
            monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: True)
            posted: list[dict[str, Any]] = []

            class _OkResp:
                status_code = 200

            monkeypatch.setattr(
                playback_sync.requests,
                "post",
                lambda url, json=None, **kw: posted.append({"url": url, "json": json}) or _OkResp(),
            )
            resp2 = tc.put(
                "/api/playback/accel-config",
                json={"head_cache_enabled": False, "head_cache_mb_per_file": 12},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp2.status_code == 200
            assert len(posted) == 1
            assert posted[0]["json"] == {"accel_only": True}

            # 3) 播放面收到 /api/dl2/internal/sync {"accel_only": True}：只清 accel 缓存，不动 :8097 与 302 缓存
            monkeypatch.undo()  # 恢复真实 apply_local_playback_invalidation
            rp_reloaded = {"cnt": 0}
            pb_cleared = {"cnt": 0}
            dl2_cleared = {"cnt": 0}
            monkeypatch.setattr(dl2_reverse_proxy, "reload_reverse_proxy", lambda: rp_reloaded.__setitem__("cnt", rp_reloaded["cnt"] + 1) or {})
            monkeypatch.setattr(dl2_reverse_proxy, "clear_pb_source_cache", lambda: pb_cleared.__setitem__("cnt", pb_cleared["cnt"] + 1))
            monkeypatch.setattr(dl2_redirect.dl2_link_cache, "clear", lambda: dl2_cleared.__setitem__("cnt", dl2_cleared["cnt"] + 1))

            assert playback_accel._CONFIG_CACHE_VAL is not None
            r_sync = tc.post("/api/dl2/internal/sync", json={"accel_only": True})
            assert r_sync.status_code == 200
            assert playback_accel._CONFIG_CACHE_VAL is None
            assert rp_reloaded["cnt"] == 0
            assert pb_cleared["cnt"] == 0
            assert dl2_cleared["cnt"] == 0
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        playback_accel.invalidate_accel_config_cache()
        engine.dispose()


def test_r3_4_reverse_proxy_heal_never_kicks_running_and_backs_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[R3-4] 自愈绝不踢断健康运行监听、不重试永久配置/端口冲突错误，暂态读库错误按指数退避限次且 dl_changed 重置。"""
    # 1) running=True 且残留 _LAST_ERROR（如多目标中另一端口失败）-> 禁止自愈
    monkeypatch.setattr(
        dl2_reverse_proxy,
        "get_reverse_proxy_status",
        lambda: {"enabled": True, "running": True, "last_error": "端口 8098 绑定失败"},
    )
    assert dl2_reverse_proxy.is_reverse_proxy_transient_error() is False

    # 2) running=False 且为非暂态端口/配置错误 -> 禁止自愈
    monkeypatch.setattr(dl2_reverse_proxy, "_LAST_ERROR_TRANSIENT", False)
    monkeypatch.setattr(
        dl2_reverse_proxy,
        "get_reverse_proxy_status",
        lambda: {"enabled": True, "running": False, "last_error": "端口 8097 绑定失败"},
    )
    assert dl2_reverse_proxy.is_reverse_proxy_transient_error() is False

    # 3) running=False 且为暂态冷启读库错误 -> 指数退避 + 最多 5 次 + dl_changed 重置
    monkeypatch.setattr(dl2_reverse_proxy, "_LAST_ERROR_TRANSIENT", True)
    monkeypatch.setattr(
        dl2_reverse_proxy,
        "get_reverse_proxy_status",
        lambda: {"enabled": True, "running": False, "last_error": "读取反代配置失败：database is locked"},
    )
    assert dl2_reverse_proxy.is_reverse_proxy_transient_error() is True

    fake_now = {"t": 1000.0}
    monkeypatch.setattr(playback_sync.time, "monotonic", lambda: fake_now["t"])
    monkeypatch.setattr(dl2_reverse_proxy, "is_reverse_proxy_enabled", lambda: True)
    reloads = {"cnt": 0}
    monkeypatch.setattr(
        dl2_reverse_proxy,
        "reload_reverse_proxy",
        lambda: reloads.__setitem__("cnt", reloads["cnt"] + 1) or {"running": False},
    )
    monkeypatch.setattr(playback_sync, "apply_local_playback_invalidation", lambda **_kw: {"ok": True})

    watcher = playback_sync.PlaybackStateWatcher(interval_sec=5.0)
    dl_sig = {"v": "dl_v1"}
    monkeypatch.setattr(watcher, "_read_db_stamps", lambda: (dl_sig["v"], {}, ""))

    # 第 1 次立即尝试
    watcher.poll_once()
    assert reloads["cnt"] == 1
    # 5 秒后在 10s 退避窗内，不触发
    fake_now["t"] += 5.0
    watcher.poll_once()
    assert reloads["cnt"] == 1
    # +10s 后触发第 2 次
    fake_now["t"] += 6.0
    watcher.poll_once()
    assert reloads["cnt"] == 2
    # +15s（< 20s 退避）不触发，再 +6s 触发第 3 次
    fake_now["t"] += 15.0
    watcher.poll_once()
    assert reloads["cnt"] == 2
    fake_now["t"] += 6.0
    watcher.poll_once()
    assert reloads["cnt"] == 3
    # 推进至打满上限 5 次
    fake_now["t"] += 100.0
    watcher.poll_once()
    assert reloads["cnt"] == 4
    fake_now["t"] += 200.0
    watcher.poll_once()
    assert reloads["cnt"] == 5
    # 超过上限后无论推进多久不再重试
    fake_now["t"] += 1000.0
    watcher.poll_once()
    assert reloads["cnt"] == 5
    # 配置变更 dl_changed 重置自愈计数
    dl_sig["v"] = "dl_v2"
    watcher.poll_once()
    assert watcher._rp_heal_attempts == 0


def test_r3_5_tg_user_monitor_exponential_backoff_and_shutdown_break(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[R3-5] TG 个人号断线重连严格指数退避（2→4→8），仅建连正常返回后重置为 2；停机立即 break 不误打告警。"""
    from app.services.telegram_user_monitor import TelegramUserMonitorManager

    mgr = TelegramUserMonitorManager()
    monkeypatch.setattr("app.services.telegram_user_monitor.is_telethon_available", lambda: True)
    monkeypatch.setattr(
        mgr,
        "_load_config_with_retry",
        lambda: {
            "enabled": True,
            "api_id": "12345",
            "api_hash": "hash",
            "session_string": "sess",
            "monitored_chats": [{"id": "-1001", "enabled": True}],
        },
    )

    waits: list[float] = []
    attempts = {"n": 0}

    async def _fake_listen(_cfg: dict[str, Any], _chats: list[dict[str, Any]]) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise ConnectionError("network reset")
        if attempts["n"] == 4:
            # 模拟成功建连并正常返回（清空 _last_error）
            mgr._last_error = None
            return
        if attempts["n"] == 5:
            raise ConnectionError("fail after reset")
        # 第 6 次：在抛错同时触发 stop，不应等待也不应继续循环
        mgr._stop.set()
        raise ConnectionError("shutdown interrupted")

    monkeypatch.setattr(mgr, "_listen_loop", _fake_listen)

    def _rec_wait(timeout: float | None = None) -> bool:
        waits.append(float(timeout or 0.0))
        return False

    monkeypatch.setattr(mgr._reload_ev, "wait", _rec_wait)
    mgr._run()

    # 第 1~3 次失败严格指数退避：2.0 -> 4.0 -> 8.0；第 4 次成功后重置，第 5 次重新从 2.0 开始；第 6 次停机不 wait
    assert waits == [2.0, 4.0, 8.0, 2.0]

    # 额外验证 life_115_daemon 与 telegram_bot_manager 停机时立即 break，不误打日志也不吃满等待超时
    from app.extensions.runtime.telegram_bot_manager import TelegramBotManager
    from app.services.lsdir_engine.life_115_daemon import Cloud115LifeRealtimeDaemon

    life_d = Cloud115LifeRealtimeDaemon()
    life_waited = {"cnt": 0}

    def _life_boom():
        life_d._stop_event.set()
        raise RuntimeError("shutdown race")

    monkeypatch.setattr(life_d, "poll_once", _life_boom)
    monkeypatch.setattr(life_d._stop_event, "wait", lambda timeout=None: False)
    monkeypatch.setattr(life_d._wake_event, "wait", lambda timeout=None: life_waited.__setitem__("cnt", life_waited["cnt"] + 1) or False)
    life_d._run_loop()
    assert life_waited["cnt"] == 0

    bot_m = TelegramBotManager()
    bot_waited = {"cnt": 0}
    bot_logged = {"cnt": 0}

    def _bot_boom():
        bot_m._stop.set()
        raise RuntimeError("shutdown race")

    monkeypatch.setattr(bot_m, "_load_runtime", _bot_boom)
    monkeypatch.setattr(bot_m, "_record_bot_log", lambda **_kw: bot_logged.__setitem__("cnt", bot_logged["cnt"] + 1))
    monkeypatch.setattr(bot_m._wakeup, "wait", lambda timeout=None: bot_waited.__setitem__("cnt", bot_waited["cnt"] + 1) or False)
    bot_m._run()
    assert bot_waited["cnt"] == 0
    assert bot_logged["cnt"] == 0


def test_r3_cleanups_ephemeral_none_item_cache_epoch_and_incremental_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """顺手收口：submit_ephemeral 返回 None 不卡死标记；_sync_pb_source_epoch 同清 _emby_item_cache；增量路径上限 64。"""
    # 1) playback_accel submit_ephemeral 返回 None 不卡死 _CONFIG_REFRESH_INFLIGHT 与 _INFLIGHT_WRITES
    from app.services.background_jobs import background_job_manager

    monkeypatch.setattr(background_job_manager, "submit_ephemeral", lambda *a, **kw: None)
    monkeypatch.setattr(playback_accel, "head_cache_dir", lambda: tmp_path)
    playback_accel._CONFIG_REFRESH_INFLIGHT = False
    playback_accel._CONFIG_LAST_FAIL_MONO = 0.0
    playback_accel._schedule_bg_config_refresh()
    assert playback_accel._CONFIG_REFRESH_INFLIGHT is False

    ok_w = playback_accel.put_head_chunk_async("tv/ep1.mkv", b"ABCD", drive_key="quark", fid="f1", file_size=4)
    assert ok_w is True
    assert len(playback_accel._INFLIGHT_WRITES) == 0
    assert playback_accel.get_head_chunk_slice("tv/ep1.mkv", 0, 3, drive_key="quark", fid="f1", file_size=4) == b"ABCD"

    # 2) dl2_reverse_proxy: clear_pb_source_cache() 同时失效 _emby_item_cache
    items_hits = {"n": 0}

    class _ItemEmby(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_GET(self) -> None:  # noqa: N802
            if "/Items" in self.path:
                items_hits["n"] += 1
                body = json.dumps(
                    {"Items": [{"Id": "501", "Path": "http://10.0.0.9:5116/dl2/115/剧/e1.mkv"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv, base_url = _start_http_server(_ItemEmby)
    try:
        from app.services.dl2_redirect_parts.primitives import DirectLink

        monkeypatch.setattr(dl2_redirect, "is_dl2_enabled", lambda: True)
        monkeypatch.setattr(
            dl2_redirect,
            "resolve_for_redirect_in_fresh_session",
            lambda *_a, **_kw: (
                DirectLink(account_id=1, account_name="a1", url="https://cdn.example/e1.mkv", fid="f501", size=1024, mode="redirect"),
                "hit",
                1.0,
                1.0,
            ),
        )
        monkeypatch.setattr(dl2_redirect, "get_dl2_playback_options", lambda _db: {"quark_intranet_transport": "auto"})
        asgi_app = dl2_reverse_proxy._build_proxy_asgi_app(
            {"id": "t_r3", "type": "emby", "target_url": base_url, "listen_addr": ":18098"},
            networks=[],
        )

        async def _check_epoch() -> None:
            transport = httpx.ASGITransport(app=asgi_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r1 = await client.get("/emby/Videos/501/stream.mkv?api_key=tk501")
                assert r1.status_code == 302
                assert items_hits["n"] == 1
                # 未清缓存时二次命中 _emby_item_cache（仍为 1）
                r2 = await client.get("/emby/Videos/501/stream.mkv?api_key=tk501")
                assert r2.status_code == 302
                assert items_hits["n"] == 1
                # clear_pb_source_cache() 后 epoch 推进，强制清空 _emby_item_cache 重拉上游
                dl2_reverse_proxy.clear_pb_source_cache()
                r3 = await client.get("/emby/Videos/501/stream.mkv?api_key=tk501")
                assert r3.status_code == 302
                assert items_hits["n"] == 2

        asyncio.run(_check_epoch())
    finally:
        srv.shutdown()
        srv.server_close()

    # 3) incremental_ops changed_strm_paths 上限 <= 64
    from app.models.drive_account import DriveAccount
    from app.services import dl302_strm
    from app.services.dl302_strm_parts import incremental_ops
    from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp

    engine, SessionCls = _make_isolated_db(tmp_path, "r3_inc.db")
    try:
        strm_root = tmp_path / "strm_cap"
        strm_root.mkdir()
        captured_post: list[dict[str, Any]] = []
        monkeypatch.setattr(incremental_ops, "validate_strm_root_path", lambda p: Path(p).resolve())
        monkeypatch.setattr(
            dl302_strm,
            "load_effective_strm_config",
            lambda _db: {
                "strm_enabled": True,
                "strm_root_dir": str(strm_root),
                "strm_prefix_url": "http://127.0.0.1:5116",
                "strm_mode": "independent",
                "strm_layout": "account",
                "dl2_strm_drives": ["115"],
                "strm_auto_refresh_media": True,
            },
        )
        monkeypatch.setattr(
            dl302_strm,
            "_dispatch_strm_phase3_post_hooks",
            lambda **kw: captured_post.append(kw) or {},
        )
        with SessionCls() as db:
            acc = DriveAccount(
                name="acc115",
                drive_type="115",
                enabled=True,
                cookie="UID=1",
                config_json=json.dumps({"cookie": "UID=1", "strm_scan_path": "/媒体"}),
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            ops = [
                IncrementalStrmOp(
                    op="upsert",
                    full_path=f"/媒体/剧/E{i:03d}.mkv",
                    fid=f"f{i}",
                    pick_code=f"pc{i}",
                    file_size=1024,
                )
                for i in range(80)
            ]
            res = incremental_ops.apply_incremental_strm_ops(db, account=acc, ops=ops)
            assert res["added"] == 80
            assert len(captured_post) == 1
            assert len(captured_post[0]["stats"]["changed_strm_paths"]) == 64
    finally:
        engine.dispose()
