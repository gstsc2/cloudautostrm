"""v2.45.2 后端结构加固与 telegram_bot/handlers.py 拆薄专项回归测试。

覆盖五大板块：
1. 6 处云盘写入口接入 account_write_coordinator（防撞/释放/不长持流式锁/单备源超时跳过/写代际推进）
2. main.py 与 6 个模块的优雅停机钩子（幂等性、暂停态唤醒、关后懒重建可继续 submit）
3. core -> services 清零与 NO_CORE_IMPORT_SERVICE 硬门禁、AccountWriteBusyError 双路径恒等、write_gate IO 守卫、outbound 配置读写
4. dl2_redirect._ADAPTER_INIT_LOCKS 与 webdav_accounts._AUTH_VERIFIED_CACHE / _AUTH_FAILURES 容量上限裁剪
5. TelegramBotHandler 6-Mixin MRO 完整性、87 个原方法无遗漏无重名覆盖、_open_session() 兼容 monkeypatch SessionLocal
"""

from __future__ import annotations

import ast
from collections import deque
from contextlib import contextmanager
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.errors import AccountWriteBusyError as CoreAccountWriteBusyError
from app.core.exception_handlers import http_error_handler
from app.core.http import http_request
from app.core.outbound import load_outbound_proxy_config, save_outbound_proxy_config
from app.db.base import Base
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.services import (
    account_write_coordinator,
    custom_plugins,
    dl2_redirect,
    dl2_reverse_proxy,
    drive_trash,
    library_delete,
    library_migrate,
    media_discovery,
    native_cas,
    telegram_capture,
    tmdb_cache,
    webdav_accounts,
    write_gate,
)
from app.services.account_write_coordinator import (
    AccountWriteBusyError,
    acquire_account_write,
    find_overlapping_active_writes,
    get_write_epoch,
    normalize_account_key,
)
from app.services.monitor_organize import renumber as variety_renumber


BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"


def _make_memory_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _hold_write_lock_in_bg(account_key: str, paths: list[str] | str, owner: str = "other_writer"):
    acquired = threading.Event()
    release = threading.Event()

    def _worker():
        with acquire_account_write(account_key, paths=paths, owner=owner, wait_seconds=5.0):
            acquired.set()
            release.wait(timeout=10.0)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    assert acquired.wait(timeout=5.0), "background lock failed to acquire"
    return t, release


# =============================================================================
# 一、6 处云盘写入口接入 account_write_coordinator
# =============================================================================


def test_drive_trash_acquires_write_lock_and_maps_409_when_busy(monkeypatch):
    Session = _make_memory_session()
    with Session() as db:
        acc = DriveAccount(name="quark_main", drive_type="quark", cookie="k=v", enabled=True)
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)

        fake_adapter = MagicMock()
        fake_adapter.delete_semantics = "recycle"
        fake_adapter.supports_recycle = True
        fake_adapter.get_fids.return_value = [{"file_path": "/媒体库/电影/A.mkv", "fid": "fid-1"}]
        fake_adapter.delete.return_value = {"code": 0}

        # 缩短等待时间验证冲突时立刻抛出 AccountWriteBusyError（不吞错）
        orig_acquire = drive_trash.acquire_account_write

        def _short_acquire(account_key, *, paths="/", owner="drive_trash", wait_seconds=15.0):
            return orig_acquire(account_key, paths=paths, owner=owner, wait_seconds=0.05)

        monkeypatch.setattr(drive_trash, "acquire_account_write", _short_acquire)

        acc_key = normalize_account_key("quark_main")
        t, release = _hold_write_lock_in_bg(acc_key, ["/媒体库/电影"])
        try:
            with pytest.raises(AccountWriteBusyError) as exc_info:
                drive_trash.trash_drive_files(
                    db,
                    account_id=acc_id,
                    paths=["/媒体库/电影/A.mkv"],
                    dry_run=False,
                    confirm=True,
                    adapter_override=fake_adapter,
                )
            # 验证全局异常处理器映射为 409 ACCOUNT_WRITE_BUSY
            resp = http_error_handler(None, exc_info.value)  # type: ignore[arg-type]
            assert resp.status_code == 409
            fake_adapter.delete.assert_not_called()
        finally:
            release.set()
            t.join(timeout=5.0)

        # 释放后正常执行并推进写代际
        before_epoch = get_write_epoch(acc_key, "/媒体库/电影")
        res = drive_trash.trash_drive_files(
            db,
            account_id=acc_id,
            paths=["/媒体库/电影/A.mkv"],
            dry_run=False,
            confirm=True,
            adapter_override=fake_adapter,
        )
        assert res["ok"] is True
        assert get_write_epoch(acc_key, "/媒体库/电影") > before_epoch
        assert find_overlapping_active_writes(acc_key, "/媒体库/电影") == []


def test_library_delete_locks_on_real_delete_not_dry_run(monkeypatch, tmp_path):
    Session = _make_memory_session()
    with Session() as db:
        acc = DriveAccount(name="189_lib", drive_type="cloud189", cookie="{}", enabled=True)
        db.add(acc)
        db.commit()

        fake_adapter = MagicMock()
        fake_adapter.drive_type = "cloud189"
        monkeypatch.setattr(library_delete, "resolve_write_adapter", lambda _db, _n: (fake_adapter, "189_lib"))
        monkeypatch.setattr(library_delete, "load_effective_strm_config", lambda _db: {"strm_root_dir": str(tmp_path)})

        orig_acquire = library_delete.acquire_account_write
        monkeypatch.setattr(
            library_delete,
            "acquire_account_write",
            lambda acc_key, *, paths="/", owner="library_delete", wait_seconds=15.0: orig_acquire(
                acc_key, paths=paths, owner=owner, wait_seconds=0.05
            ),
        )

        acc_key = normalize_account_key("189_lib")
        work_path = "/媒体库/剧集/测试作品 (2026)"
        t, release = _hold_write_lock_in_bg(acc_key, [work_path])
        try:
            # dry_run=True 绝不加锁
            preview = library_delete.delete_work(db, work_path=work_path, account_name="189_lib", dry_run=True)
            assert preview["ok"] is True and preview["dry_run"] is True

            # dry_run=False 撞锁抛出 AccountWriteBusyError
            with pytest.raises(AccountWriteBusyError):
                library_delete.delete_work(db, work_path=work_path, account_name="189_lib", dry_run=False)
        finally:
            release.set()
            t.join(timeout=5.0)


def test_renumber_variety_only_locks_when_dry_run_false(monkeypatch):
    Session = _make_memory_session()

    class _FakeAdapter:
        account_name = "acc_var"
        is_active = True
        supports_move = True

        def ls_dir(self, fid):
            return [
                {"fid": "f1", "file_name": "测试综艺.第1期.上.mp4", "dir": False},
                {"fid": "f2", "file_name": "测试综艺.第1期.下.mp4", "dir": False},
            ]

        def rename(self, fid, new_name):
            return {"code": 0, "data": {"fid": fid}}

    fake_adapter = _FakeAdapter()

    class _FakeMgr:
        def __init__(self, db, no_login=True):
            self.manager = SimpleNamespace(
                get_adapter=lambda name: fake_adapter,
                get_default_adapter=lambda: fake_adapter,
            )

        def get_adapter_for_task(self, *_a, **_kw):
            return fake_adapter

    monkeypatch.setattr(variety_renumber, "DatabaseAccountManager", _FakeMgr)
    monkeypatch.setattr(variety_renumber.applier, "path_to_fid", lambda _ad, _p: "root-fid")

    orig_acquire = variety_renumber.acquire_account_write
    seen_owners: list[str] = []

    @contextmanager
    def _spy_acquire(acc_key, *, paths="/", owner="variety_renumber", wait_seconds=60.0):
        seen_owners.append(owner)
        with orig_acquire(acc_key, paths=paths, owner=owner, wait_seconds=0.05):
            yield

    monkeypatch.setattr(variety_renumber, "acquire_account_write", _spy_acquire)

    acc_key = normalize_account_key("acc_var")
    root_dir = "/媒体库/综艺/测试综艺"
    with Session() as db:
        t, release = _hold_write_lock_in_bg(acc_key, [root_dir])
        try:
            # dry_run=True 不加锁、不被阻塞
            res_dry = variety_renumber.renumber_variety(
                db, root=root_dir, account_name="acc_var", dry_run=True
            )
            assert res_dry["ok"] is True
            assert seen_owners == []

            # dry_run=False 撞锁抛出 AccountWriteBusyError
            with pytest.raises(AccountWriteBusyError):
                variety_renumber.renumber_variety(
                    db, root=root_dir, account_name="acc_var", dry_run=False
                )
        finally:
            release.set()
            t.join(timeout=5.0)

        # 释放后正常执行并释放锁
        seen_owners.clear()
        res_real = variety_renumber.renumber_variety(
            db, root=root_dir, account_name="acc_var", dry_run=False
        )
        assert res_real["ok"] is True
        assert seen_owners == ["variety_renumber"]
        assert find_overlapping_active_writes(acc_key, root_dir) == []


def test_native_cas_skips_busy_target_without_aborting_others(monkeypatch, tmp_path):
    Session = _make_memory_session()
    with Session() as db:
        src = DriveAccount(name="src_189", drive_type="cloud189", cookie="{}", enabled=True, priority=1)
        t1 = DriveAccount(name="busy_115", drive_type="115", cookie="{}", enabled=True, priority=2)
        t2 = DriveAccount(name="free_139", drive_type="cloud139", cookie="{}", enabled=True, priority=3)
        db.add_all([src, t1, t2])
        db.commit()
        src_id, t1_id, t2_id = int(src.id), int(t1.id), int(t2.id)

    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(tmp_path / "dl302.db"), raising=False)
    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", lambda create=False: tmp_path / "cas_store")
    (tmp_path / "cas_store").mkdir(parents=True, exist_ok=True)

    import app.db.session as db_session_mod
    monkeypatch.setattr(db_session_mod, "SessionLocal", Session)

    fake_hashes = native_cas.cas_rapid_upload.FileHashes(
        size=1024,
        md5="a" * 32,
        sha1="b" * 40,
        sha256="c" * 64,
        pre_sha1="d" * 40,
        pre_md5="e" * 32,
        slice_md5="f" * 32,
    )
    monkeypatch.setattr(native_cas, "lookup_cached_hashes", lambda *_a, **_kw: fake_hashes)
    monkeypatch.setattr(native_cas, "extract_dl302_cas_base_paths", lambda _acc: ["/媒体库"])
    monkeypatch.setattr(native_cas.AdapterFactory, "create_adapter", lambda dtype, config=None, account_name="": SimpleNamespace(drive_type=dtype, account_name=account_name))

    called_targets: list[str] = []

    def _fake_rapid(ad, dtype, **kwargs):
        called_targets.append(ad.account_name)
        return SimpleNamespace(matched=True, reused=False, file_id=f"fid-{ad.account_name}", remote_path="/cas/a.mp4", reason="ok")

    monkeypatch.setattr(native_cas.cas_rapid_upload, "attempt_rapid_upload", _fake_rapid)
    monkeypatch.setattr(native_cas.cas_rapid_upload, "_ensure_remote_dir", lambda *_a, **_kw: "dir-fid")
    monkeypatch.setattr(native_cas.cloud189_upload, "upload_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr("app.services.dl302_cas.refresh_dl302_cas_output_directory_cache", lambda *_a, **_kw: None)

    orig_acquire = native_cas.acquire_account_write
    monkeypatch.setattr(
        native_cas,
        "acquire_account_write",
        lambda acc_key, *, paths="/", owner="native_cas", wait_seconds=30.0: orig_acquire(
            acc_key, paths=paths, owner=owner, wait_seconds=0.05
        ),
    )

    # 预插入一个 CAS 任务与文件项
    conn = native_cas._connect_db()
    try:
        now_iso = native_cas._now_iso()
        conn.execute(
            "INSERT INTO dl302_cas_tasks(task_id, drive_type, account, status, total_items, total_bytes, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            ("cas-test-busy", "cloud189", "src_189", "pending", 1, 1024, now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO dl302_cas_task_items(task_id, file_id, file_path, name, size, status, stage, stage_done, stage_total, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("cas-test-busy", "f-src", "/媒体库/电影/Demo.mp4", "Demo.mp4", 1024, "pending", "pending", 0, 1024, now_iso, now_iso),
        )
        conn.commit()
    finally:
        conn.close()

    # 仅锁住备源账号 1（busy_115），备源账号 2（free_139）应不受影响正常完成
    t, release = _hold_write_lock_in_bg(normalize_account_key("busy_115"), ["/cas_root/电影"])
    try:
        native_cas._execute_cas_task_worker(
            "cas-test-busy",
            account_id=src_id,
            drive_type="cloud189",
            account_name="src_189",
            base_paths=["/媒体库"],
            cas_root_dir="/cas_root",
            fast_compute=True,
            target_account_ids=[t1_id, t2_id],
        )
    finally:
        release.set()
        t.join(timeout=5.0)

    # busy_115 超时跳过，free_139 正常秒传成功
    assert "busy_115" not in called_targets
    assert "free_139" in called_targets
    task_after = native_cas.get_native_cas_task("cas-test-busy")
    assert task_after["status"] == "done"
    assert task_after["done_items"] == 1


def test_library_migrate_advances_write_epoch_and_does_not_hold_lock_during_stream(monkeypatch):
    Session = _make_memory_session()
    with Session() as db:
        src = DriveAccount(name="mig_src", drive_type="quark", cookie="{}", enabled=True)
        dst = DriveAccount(name="mig_dst", drive_type="cloud189", cookie="{}", enabled=True)
        db.add_all([src, dst])
        db.commit()
        op = OperationLog(
            module="library_migrate",
            action="migrate",
            status="running",
            summary="init",
            detail_json='{"src_account":"mig_src","dst_account":"mig_dst","src_path":"/源/片","dst_path":"/目标/片","conflict_policy":"overwrite","switch_strm":false,"delete_src":false}',
        )
        db.add(op)
        db.commit()
        job_id = int(op.id)

    monkeypatch.setattr(library_migrate, "SessionLocal", Session)
    monkeypatch.setattr(library_migrate, "resolve_write_adapter", lambda _db, name: (SimpleNamespace(account_name=name), name))
    monkeypatch.setattr(library_migrate, "_ensure_dst_dir_fid", lambda *_a, **_kw: "dst-parent-fid")
    monkeypatch.setattr(library_migrate, "_run_hooks", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr("app.services.native_cas.lookup_cached_hashes", lambda *_a, **_kw: None)

    class _FakeResp:
        headers = {"Content-Length": "4"}

        def iter_content(self, chunk_size=1024):
            yield b"data"

        def close(self):
            return None

    monkeypatch.setattr(library_migrate, "_open_source_stream", lambda *_a, **_kw: _FakeResp())

    dst_key = normalize_account_key("mig_dst")
    active_during_stream: list[list[dict]] = []

    def _fake_upload_stream(*_a, **_kw):
        # 红线验证：流式上传期间绝不持有目标账号写锁
        active_during_stream.append(find_overlapping_active_writes(dst_key, "/目标/片"))

    monkeypatch.setattr(library_migrate.cloud189_upload, "upload_stream", _fake_upload_stream)

    before_epoch = get_write_epoch(dst_key, "/目标/片")
    library_migrate._run_native_migrate_job(
        job_id,
        files=[{"rel": "ep1.mp4", "size": 4, "fid": "f1"}],
        cancel_event=threading.Event(),
    )
    after_epoch = get_write_epoch(dst_key, "/目标/片")
    assert active_during_stream == [[]]
    assert after_epoch > before_epoch


# =============================================================================
# 二、优雅停机钩子幂等与懒重建
# =============================================================================


def test_shutdown_hooks_idempotent_and_executors_lazy_rebuild():
    # 1. dl2_reverse_proxy.stop_reverse_proxy 幂等
    dl2_reverse_proxy.stop_reverse_proxy()
    dl2_reverse_proxy.stop_reverse_proxy()

    # 2. native_cas: 唤醒暂停态 + 置位取消态 + 关后懒重建可继续 submit
    pause_ev = threading.Event()
    pause_ev.set()
    cancel_ev = threading.Event()
    with native_cas._RUNTIME_LOCK:
        native_cas._TASK_CONTROLS["__test_shutdown_task__"] = {"pause": pause_ev, "cancel": cancel_ev}
    try:
        native_cas.shutdown_native_cas_executor(wait=False)
        native_cas.shutdown_native_cas_executor(wait=False)  # 幂等二次调用
        assert cancel_ev.is_set() is True
        assert pause_ev.is_set() is False
        # 懒重建后可继续提交任务
        fut = native_cas._get_cas_exec_pool().submit(lambda: "cas_rebuilt")
        assert fut.result(timeout=5.0) == "cas_rebuilt"
    finally:
        with native_cas._RUNTIME_LOCK:
            native_cas._TASK_CONTROLS.pop("__test_shutdown_task__", None)

    # 3. 其余 4 个线程池停机幂等 + 懒重建可继续提交任务
    tmdb_cache.shutdown_tmdb_cache_executors(wait=False)
    tmdb_cache.shutdown_tmdb_cache_executors(wait=False)
    assert tmdb_cache._get_refresh_executor().submit(lambda: 1).result(timeout=5.0) == 1
    assert tmdb_cache._get_touch_executor().submit(lambda: 2).result(timeout=5.0) == 2

    media_discovery.shutdown_media_discovery_executor(wait=False)
    media_discovery.shutdown_media_discovery_executor(wait=False)
    assert media_discovery._get_discovery_executor().submit(lambda: 3).result(timeout=5.0) == 3

    custom_plugins.shutdown_custom_plugin_executor(wait=False)
    custom_plugins.shutdown_custom_plugin_executor(wait=False)
    assert custom_plugins._get_custom_exec_pool().submit(lambda: 4).result(timeout=5.0) == 4

    telegram_capture.shutdown_telegram_capture_executor(wait=False)
    telegram_capture.shutdown_telegram_capture_executor(wait=False)
    assert telegram_capture._get_tg_share_executor().submit(lambda: 5).result(timeout=5.0) == 5


# =============================================================================
# 三、core -> services 清零、硬门禁、双路径恒等与钩子兼容
# =============================================================================


def test_core_import_service_zero_and_hard_gate(tmp_path):
    import sys

    scripts_dir = str(BACKEND_DIR / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import check_architecture_bounds as arch_gate

    assert "NO_CORE_IMPORT_SERVICE" in arch_gate.HARD_ZERO_RULES
    findings = arch_gate.scan_architecture_bounds(APP_DIR)
    core_findings = [f for f in findings if f["rule"] == "NO_CORE_IMPORT_SERVICE"]
    assert core_findings == [], f"Unexpected core->services imports: {core_findings}"

    # 负面验证：合成一个 core/bad.py 引入 app.services 必须被硬红线拦下
    fake_app = tmp_path / "app"
    (fake_app / "core").mkdir(parents=True)
    (fake_app / "core" / "bad.py").write_text("from app.services import operation_logs\n", encoding="utf-8")
    bad_findings = arch_gate.scan_architecture_bounds(fake_app)
    assert any(f["rule"] == "NO_CORE_IMPORT_SERVICE" and f["file"] == "core/bad.py" for f in bad_findings)


def test_account_write_busy_identity_write_gate_strict_io_and_outbound_config(monkeypatch, caplog):
    import logging

    # 1. 双路径恒等
    assert CoreAccountWriteBusyError is AccountWriteBusyError
    assert CoreAccountWriteBusyError is account_write_coordinator.AccountWriteBusyError

    # 2. WRITE_GATE_STRICT_IO=1 仍通过 register_io_guard 触发 write_gate 内 HTTP 请求告警
    monkeypatch.setenv("WRITE_GATE_STRICT_IO", "1")
    dummy_session = SimpleNamespace(request=lambda **_kw: SimpleNamespace(status_code=200))
    Session = _make_memory_session()
    with Session() as db:
        with caplog.at_level(logging.WARNING, logger="app.services.write_gate"):
            resp = write_gate.run_in_write_gate(
                db,
                lambda: http_request("GET", "https://example.invalid/test", session=dummy_session),  # type: ignore[arg-type]
                task="test_strict_io",
                module="test",
                register_heartbeat=False,
            )
        assert resp.status_code == 200
        assert any("WRITE_GATE_STRICT_IO" in rec.getMessage() for rec in caplog.records)

        # 3. load/save_outbound_proxy_config 经由 app.db.config_store 读写正常
        saved = save_outbound_proxy_config(
            db,
            {
                "enabled": True,
                "url": "http://192.168.1.2:7890",
                "scope": ["tmdb", "telegram"],
                "timeout_s": 12.0,
            },
        )
        db.commit()
        loaded = load_outbound_proxy_config(db)
        assert saved["enabled"] is True
        assert loaded["enabled"] is True
        assert loaded["url"] == "http://192.168.1.2:7890"
        assert loaded["scope"] == ["tmdb", "telegram"]
        assert loaded["timeout_s"] == 12.0


# =============================================================================
# 四、3 处进程内内存字典容量上限裁剪
# =============================================================================


def test_bounded_in_memory_dicts_prune_on_overflow(monkeypatch):
    # 1. dl2_redirect._ADAPTER_INIT_LOCKS
    monkeypatch.setattr(dl2_redirect, "_ADAPTER_INIT_LOCKS_MAXSIZE", 16)
    with dl2_redirect._ADAPTER_INIT_LOCKS_GUARD:
        orig_locks = dict(dl2_redirect._ADAPTER_INIT_LOCKS)
        dl2_redirect._ADAPTER_INIT_LOCKS.clear()
    try:
        held_lock = dl2_redirect._get_adapter_init_lock(999999)
        assert held_lock.acquire(blocking=False)
        try:
            for aid in range(1, 50):
                dl2_redirect._get_adapter_init_lock(aid)
            with dl2_redirect._ADAPTER_INIT_LOCKS_GUARD:
                assert len(dl2_redirect._ADAPTER_INIT_LOCKS) <= 16
                assert 999999 in dl2_redirect._ADAPTER_INIT_LOCKS  # 已加锁条目绝不被误删
        finally:
            held_lock.release()
        dl2_redirect.dl2_adapter_cache.pop(999999)
        with dl2_redirect._ADAPTER_INIT_LOCKS_GUARD:
            assert 999999 not in dl2_redirect._ADAPTER_INIT_LOCKS
    finally:
        with dl2_redirect._ADAPTER_INIT_LOCKS_GUARD:
            dl2_redirect._ADAPTER_INIT_LOCKS.clear()
            dl2_redirect._ADAPTER_INIT_LOCKS.update(orig_locks)

    # 2. webdav_accounts._AUTH_VERIFIED_CACHE & _AUTH_FAILURES
    webdav_accounts.reset_webdav_runtime_state()
    monkeypatch.setattr(webdav_accounts, "_AUTH_VERIFIED_CACHE_MAXSIZE", 16)
    monkeypatch.setattr(webdav_accounts, "_AUTH_FAILURES_MAXSIZE", 16)
    try:
        now = time.monotonic()
        with webdav_accounts._LOCK:
            for i in range(40):
                webdav_accounts._AUTH_VERIFIED_CACHE[(f"u{i}", f"d{i}")] = (now + 60.0, "h")
            webdav_accounts._prune_auth_verified_cache_locked(now)
            assert len(webdav_accounts._AUTH_VERIFIED_CACHE) <= 16

        for i in range(40):
            webdav_accounts._record_auth_failure(f"10.0.0.{i}")
        with webdav_accounts._LOCK:
            assert len(webdav_accounts._AUTH_FAILURES) <= 16

        # 过期空队列在 _is_ip_rate_limited 时自动回收
        with webdav_accounts._LOCK:
            webdav_accounts._AUTH_FAILURES["198.51.100.1"] = deque([now - 120.0])
        assert webdav_accounts._is_ip_rate_limited("198.51.100.1", 12) is False
        with webdav_accounts._LOCK:
            assert "198.51.100.1" not in webdav_accounts._AUTH_FAILURES
    finally:
        webdav_accounts.reset_webdav_runtime_state()


# =============================================================================
# 五、TelegramBotHandler 6-Mixin 结构、MRO 零重名与 SessionLocal monkeypatch 兼容
# =============================================================================


EXPECTED_TELEGRAM_HANDLER_METHODS = {
    "handle_update",
    "_handle_group_or_channel_post",
    "_actions",
    "_allowed",
    "_send",
    "_send_photo",
    "_edit_or_send",
    "_answer_callback",
    "_show_home",
    "_show_tasks",
    "_show_task_detail",
    "_show_sync_tasks",
    "_show_sync_detail",
    "_show_accounts",
    "_show_account_detail",
    "_show_status",
    "_show_settings_menu",
    "_show_setting_domain",
    "_show_search_prompt",
    "_show_search_results",
    "_resume_task_editor",
    "_show_task_tmdb_prompt",
    "_show_back_cancel_home",
    "_show_task_save_subdir_prompt",
    "_apply_task_savepath_browser_selection",
    "_resume_editor",
    "_show_tmdb_results",
    "_show_task_drive_browser",
    "_show_task_account_selector",
    "_show_sync_account_selector",
    "_show_task_magic_rule_selector",
    "_show_task_share_links",
    "_show_task_share_link_detail",
    "_show_task_share_link_prompt",
    "_resolve_backup_link",
    "_check_draft_share_links",
    "_task_preview_kwargs",
    "_decorate_task_draft",
    "_auto_resolve_task_share_folder",
    "_apply_task_share_autofill",
    "_show_task_share_browser",
    "_show_task_sync_selector",
    "_show_sync_drama_selector",
    "_show_sync_path_browser",
    "_show_account_auth",
    "_start_editor",
    "_run_search_resources",
    "_show_share_candidate_picker",
    "_apply_share_text",
    "_handle_share_text",
    "_handle_message",
    "_handle_command",
    "_handle_callback",
    "_dispatch_callback",
    "_dispatch_task",
    "_dispatch_sync",
    "_dispatch_account",
    "_dispatch_settings",
    "_dispatch_tmdb_results",
    "_dispatch_search_results",
    "_dispatch_browser",
    "_dispatch_multi_select",
    "_dispatch_auth",
    "_dispatch_confirm",
    "_dispatch_back",
    "_dispatch_share_picker",
    "_dispatch_task_account_selector",
    "_dispatch_task_share_links",
    "_promote_draft_share_link",
    "_handle_backup_link_input",
    "_dispatch_sync_account_selector",
    "_dispatch_task_magic_rule_selector",
    "_handle_editor_field_click",
    "_handle_editor_save",
    "_handle_field_input",
    "_handle_task_save_subdir_input",
    "_handle_auth_code_input",
    "_handle_settings_field_click",
    "_run_async",
    "_ai_reply_keyboard",
    "_enter_ai_mode",
    "_run_ai_chat_async",
    "_dispatch_ai",
    "_show_quick_strm",
    "_show_quick_health",
    "_show_quick_offline",
    "_dispatch_quick",
}


def test_telegram_handler_mixin_structure_mro_and_session_monkeypatch(monkeypatch):
    from app.services.telegram_bot import handlers as tg_handlers
    from app.services.telegram_bot.handlers_ai import AiHandlerMixin
    from app.services.telegram_bot.handlers_browser import BrowserHandlerMixin
    from app.services.telegram_bot.handlers_editor import EditorHandlerMixin
    from app.services.telegram_bot.handlers_search import SearchHandlerMixin
    from app.services.telegram_bot.handlers_sync_account import SyncAccountHandlerMixin
    from app.services.telegram_bot.handlers_task import TaskHandlerMixin

    cls = tg_handlers.TelegramBotHandler
    mixins = (
        TaskHandlerMixin,
        BrowserHandlerMixin,
        EditorHandlerMixin,
        SearchHandlerMixin,
        SyncAccountHandlerMixin,
        AiHandlerMixin,
    )
    for m in mixins:
        assert issubclass(cls, m), f"Missing mixin {m.__name__}"

    # 零重名覆盖：6 个 Mixin + 核心类的自有方法集合互不相交
    seen: dict[str, str] = {}
    for owner_cls in (*mixins, cls):
        for name, val in owner_cls.__dict__.items():
            if not callable(val) or (name.startswith("__") and name.endswith("__")):
                continue
            assert name not in seen, f"Duplicate method {name} in {seen[name]} and {owner_cls.__name__}"
            seen[name] = owner_cls.__name__

    # 87 个原方法全部存在且可调用
    assert len(EXPECTED_TELEGRAM_HANDLER_METHODS) == 87
    for method_name in EXPECTED_TELEGRAM_HANDLER_METHODS:
        assert callable(getattr(cls, method_name, None)), f"Missing method {method_name}"

    # handlers.py 行数 < 460 且 6 个 Mixin 不导入 SessionLocal
    bot_dir = APP_DIR / "services" / "telegram_bot"
    handlers_lines = (bot_dir / "handlers.py").read_text(encoding="utf-8").splitlines()
    assert len(handlers_lines) < 460, f"handlers.py too long: {len(handlers_lines)} lines"
    for mixin_file in (
        "handlers_task.py",
        "handlers_browser.py",
        "handlers_editor.py",
        "handlers_search.py",
        "handlers_sync_account.py",
        "handlers_ai.py",
    ):
        src = (bot_dir / mixin_file).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(a.name == "SessionLocal" for a in node.names):
                raise AssertionError(f"{mixin_file} must not import SessionLocal directly")

    # _open_session 严格响应 monkeypatch.setattr(tg_handlers, "SessionLocal", ...)
    sentinel_db = object()

    @contextmanager
    def _fake_session_local():
        yield sentinel_db

    monkeypatch.setattr(tg_handlers, "SessionLocal", _fake_session_local)
    handler = cls(client=MagicMock(), config=SimpleNamespace(user_id=12345))  # type: ignore[arg-type]
    with handler._open_session() as db_obj:
        assert db_obj is sentinel_db
