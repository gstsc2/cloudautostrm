"""Batch P1 全局审计专项回归测试（P1-1 ~ P1-4）：
- P1-1 (B-02/M-17): MySQL READ COMMITTED + 读写超时 + Token 锁原子 CAS + 跨会话刷新视图 + migrate_sqlite_to_mysql 反射原样迁移
- P1-2 (B-03): /dl2/ & /dav/ 拆除路由签名 Depends(get_db) 防嵌套连接池死锁 + WebDAV 防阻塞事件循环
- P1-3 (B-04/M-10~M-16): cache_freshness_coordinator 定时器保留/Single-Flight 超时/LRU、monitor_organize 真实 account_id、
                          PB 级 queue_shards 摘要与清理、ABA 补刷无双前缀、批量刷新去重与 partial/failed、写锁与优雅停机
- P1-4 (B-11~B-15/M-26~M-30): 天翼/百度/123/光鸭 ls_dir 负面分支、115 上传 203 拒收与字节校验、AdapterFactory 改名/冒号清缓存、
                              迅雷永久删除语义、移动 CST 时区与 isFolder/query_task、百度/UC/夸克/123 刷新与隔离。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import inspect
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import weakref

import pytest
from sqlalchemy import MetaData, create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.settings import Settings
from app.db.base import Base
from app.db.drivers.mysql import MySQLDriver
from app.db.session import get_db
from app.models.drive_account import DriveAccount
from app.models.drive_account_token_lock import DriveAccountTokenLock
from app.models.monitor_organize_lock import MonitorOrganizeTaskLock
from app.models.monitor_source import MonitorSource


def test_p1_1_mysql_driver_read_committed_timeouts_and_token_lock_cas(tmp_path):
    from app.services import drive_token_lock
    from app.services.monitor_organize import runner as org_runner

    # 1. MySQLDriver 必配 READ COMMITTED、pool_recycle=1800 与 read/write_timeout=30
    cfg = Settings(
        db_driver="mysql",
        db_host="127.0.0.1",
        db_name="casx",
        db_user="root",
        db_password="pwd",
    )
    drv = MySQLDriver(cfg)
    ek = drv.engine_kwargs()
    ca = drv.connect_args()
    assert ek["isolation_level"] == "READ COMMITTED"
    assert ek["pool_recycle"] == 1800
    assert ca["connect_timeout"] == 10
    assert ca["read_timeout"] == 30
    assert ca["write_timeout"] == 30

    # 2. Token 锁原子 CAS：多线程并发抢占同一个已过期锁，有且仅有一个成功
    db_file = tmp_path / "p1_token_lock.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    LocalSession = sessionmaker(bind=eng, autoflush=False, autocommit=False, future=True)

    with LocalSession() as seed_db:
        seed_db.add(
            DriveAccountTokenLock(
                account_id=101,
                owner="expired-owner",
                locked_at_epoch=time.time() - 120.0,
                expires_at_epoch=time.time() - 60.0,
            )
        )
        seed_db.commit()

    barrier = threading.Barrier(4)
    winners: list[str] = []
    win_lock = threading.Lock()

    def _contend(idx: int) -> None:
        owner = f"worker-{idx}"
        with LocalSession() as sdb:
            barrier.wait()
            ok = drive_token_lock.acquire_token_lock(sdb, account_id=101, owner=owner, ttl_seconds=30.0)
            if ok:
                sdb.commit()
                with win_lock:
                    winners.append(owner)
            else:
                sdb.rollback()

    threads = [threading.Thread(target=_contend, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(winners) == 1, f"过期锁并发抢占只允许 1 个胜出，实际={winners}"

    # 3. acquire_token_lock_with_wait 轮询前 rollback 实时感知另一会话释放
    def _release_later() -> None:
        time.sleep(0.15)
        with LocalSession() as rdb:
            drive_token_lock.release_token_lock(rdb, account_id=101, owner=winners[0])
            rdb.commit()

    rel_t = threading.Thread(target=_release_later)
    rel_t.start()
    with LocalSession() as wait_db:
        acquired = drive_token_lock.acquire_token_lock_with_wait(
            wait_db,
            account_id=101,
            owner="waiter-1",
            ttl_seconds=30.0,
            wait_seconds=2.0,
            poll_interval=0.05,
        )
        assert acquired is True
        wait_db.commit()
    rel_t.join(timeout=5.0)

    # 4. is_stop_requested 独立短会话实时感知另一会话提交的停止信号
    with LocalSession() as s1:
        now_ep = time.time()
        s1.add(
            MonitorOrganizeTaskLock(
                task_id=1,
                run_id=9001,
                owner="test-owner",
                stop_requested=False,
                locked_at_epoch=now_ep,
                expires_at_epoch=now_ep + 300.0,
            )
        )
        s1.commit()
        # 开启 s1 的读快照
        assert org_runner.is_stop_requested(9001, db=s1) is False
        # 另一独立会话提交 stop_requested=True
        with LocalSession() as s2:
            lock_row = s2.get(MonitorOrganizeTaskLock, 1)
            lock_row.stop_requested = True
            s2.commit()
        assert org_runner.is_stop_requested(9001, db=s1) is True

    # 5. migrate_sqlite_to_mysql 源码校验：使用 MetaData().reflect() 绕过 EncryptedText
    script_src = (Path(__file__).resolve().parents[1] / "scripts" / "migrate_sqlite_to_mysql.py").read_text(
        encoding="utf-8"
    )
    assert "MetaData()" in script_src and ".reflect(bind=src_engine)" in script_src
    eng.dispose()


def test_p1_2_dl2_and_webdav_no_depends_get_db_nested_pool():
    from app.api.routes import dl2 as dl2_route
    from app.api.routes import webdav as webdav_route

    # 验证 /dl2/、POST /api/dl2/resolve、/dav 与 /dav/{path} 路由均不再声明 Depends(get_db)
    for fn in (
        dl2_route.dl2_redirect_endpoint,
        dl2_route.post_dl2_resolve,
        webdav_route.webdav_root_endpoint,
        webdav_route.webdav_path_endpoint,
    ):
        sig = inspect.signature(fn)
        for param in sig.parameters.values():
            dep = getattr(param.default, "dependency", None)
            assert dep is not get_db, f"{fn.__name__} 不应再在路由签名持有长生命周期 Depends(get_db)"


def test_p1_3_cache_freshness_timer_preserved_single_flight_and_lru(db_session):
    from app.services import cache_freshness_coordinator as cfc
    from app.services.monitor_organize import runner as org_runner

    cfc.reset_coordinator_state()
    drained_log: list[tuple[int, list[str]]] = []
    cfc.register_dirty_drain_handler(lambda acc_id, paths, src: drained_log.append((acc_id, list(paths))))
    try:
        # 1. B-04: 未匹配的 path_filter 绝不可取消原防抖定时器
        cfc.notify_mutation(
            {"id": 77, "name": "quark_main", "drive_type": "quark"},
            ["/tv"],
            write_through_done=False,
            debounce_seconds=30.0,
            source="test_b04",
        )
        res_miss = cfc.flush_dirty_dirs_now(77, path_filter="/anime")
        assert res_miss == []
        assert 77 in cfc._DEBOUNCE_TIMERS and cfc._DEBOUNCE_TIMERS[77].is_alive()
        assert "/tv" in cfc._DIRTY_DIRS.get(77, set())

        # 2. B-04: 部分消费后仍有剩余脏目录时必须保留/重建活跃防抖定时器
        cfc.notify_mutation(
            {"id": 77, "name": "quark_main", "drive_type": "quark"},
            ["/movie"],
            write_through_done=False,
            debounce_seconds=30.0,
            source="test_b04_part",
        )
        res_part = cfc.flush_dirty_dirs_now(77, path_filter="/tv")
        assert res_part == ["/tv"]
        assert 77 in cfc._DEBOUNCE_TIMERS and cfc._DEBOUNCE_TIMERS[77].is_alive()
        assert "/movie" in cfc._DIRTY_DIRS.get(77, set())

        # 3. M-13: Single-Flight 等待超时返 timed_out=True 不伪绿
        started = threading.Event()
        release = threading.Event()

        def _slow_leader():
            started.set()
            release.wait(timeout=2.0)
            return "leader-ok"

        t_leader = threading.Thread(
            target=lambda: cfc._run_single_flight(88, "/slow", _slow_leader, bypass_cooldown=True)
        )
        t_leader.start()
        assert started.wait(timeout=2.0)
        res_val, coalesced, skipped, timed_out = cfc._run_single_flight(
            88,
            "/slow",
            lambda: "should-not-run",
            bypass_cooldown=True,
            wait_timeout_seconds=0.06,
        )
        release.set()
        t_leader.join(timeout=3.0)
        assert timed_out is True and coalesced is False and res_val is None

        # 4. M-13: 有界 LRU 字典限制
        for i in range(cfc.MAX_PATH_TRACKING_ENTRIES + 50):
            cfc._lru_set(cfc._LAST_REFRESH_AT, (99, f"/p/{i}"), float(i))
        assert len(cfc._LAST_REFRESH_AT) <= cfc.MAX_PATH_TRACKING_ENTRIES

        # 5. B-04: monitor_organize 通过 account_name 解析真实 DriveAccount.id 与 drive_type
        acc = DriveAccount(
            name="org_115_real",
            drive_type="115",
            cookie="UID=1; CID=2",
            enabled=True,
            runtime_status="active",
        )
        db_session.add(acc)
        db_session.flush()
        src = MonitorSource(
            name="src_115",
            source_type="account",
            account_name="org_115_real",
            dir_path="/inbox",
            enabled=True,
        )
        db_session.add(src)
        db_session.flush()

        aid, aname, dt = org_runner._resolve_source_drive_account_meta(db_session, src, is_local=False)
        assert aid == int(acc.id) and aname == "org_115_real" and dt == "115"
        l_id, l_name, l_dt = org_runner._resolve_source_drive_account_meta(db_session, src, is_local=True)
        assert l_id == 0 and l_name == "local" and l_dt == "local"
    finally:
        cfc.register_dirty_drain_handler(None)
        cfc.shutdown_coordinator()
        cfc.reset_coordinator_state()


def test_p1_3_pb_scale_queue_shards_aba_rescan_and_batch_refresh_status(tmp_path, monkeypatch):
    from app.services import drive_account_lsdir_scan as scan_mod
    from app.services import drive_account_lsdir_static_state as st_mod

    state_dir = tmp_path / "scan_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(st_mod, "resolve_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))
    monkeypatch.setattr(st_mod, "ensure_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))

    # 1. M-12: 超 10,000 待扫队列落盘为 queue_shards，摘要与 scan_is_complete 必须正确识别
    big_queue = [{"fid": str(i), "path": f"/d/{i}"} for i in range(10005)]
    st_mod.save_lsdir_scan_checkpoint(
        501,
        "quark",
        base_path="/",
        signature="501:quark:/",
        pending_queue=big_queue,
        visited_keys=[["0", "/"]],
        scanned_dirs=50,
        cached_items=1000,
    )
    summary = st_mod.get_lsdir_checkpoint_summary(501, "quark")
    assert summary is not None
    assert summary["pending_dirs"] == 10005
    assert scan_mod.scan_is_complete(account_id=501, drive_type="quark") is False

    # 完成后必须同时清理 visited_shards 与 queue_shards
    shard_files_before = [p.name for p in state_dir.iterdir() if "queue_" in p.name]
    assert len(shard_files_before) >= 2
    st_mod.mark_lsdir_scan_completed(501, "quark", base_path="/", signature="501:quark:/")
    shard_files_after = [p.name for p in state_dir.iterdir() if "queue_" in p.name]
    assert shard_files_after == []
    assert scan_mod.scan_is_complete(account_id=501, drive_type="quark") is True

    # 2. M-14: _summarize_batch_refresh_status 杜绝全错标 completed 伪绿
    st_fail, err_fail = scan_mod._summarize_batch_refresh_status(
        [{"account_id": 1, "paths": ["/a"], "scanned_dirs": 0, "errors": ["/a: timeout"]}]
    )
    assert st_fail == "failed" and err_fail is not None
    st_part, err_part = scan_mod._summarize_batch_refresh_status(
        [{"account_id": 1, "paths": ["/a", "/b"], "scanned_dirs": 3, "errors": ["/b: 403"]}]
    )
    assert st_part == "partial" and err_part is not None
    st_ok, err_ok = scan_mod._summarize_batch_refresh_status(
        [{"account_id": 1, "paths": ["/a"], "scanned_dirs": 2, "errors": []}]
    )
    assert st_ok == "completed" and err_ok is None

    # 3. M-30: _build_runtime_lsdir_scope 兑现 v2.45.5 路径推导（default_library_root/default_save_path）
    scope = scan_mod._build_runtime_lsdir_scope(
        account_id=502,
        drive_type="123pan",
        runtime_config={"default_library_root": "/媒体库"},
    )
    assert scope["static_cache_base_path"] == "/媒体库" or "/媒体库" in scope["cache_base_paths"]


def test_p1_4_cloud189_baidu_123_guangya_lsdir_fail_closed(monkeypatch):
    from app.extensions.adapters.baidu_adapter import BaiduAdapter
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
    from app.extensions.adapters.guangya_adapter import GuangyaAdapter, _is_success
    from app.extensions.adapters.pan123_adapter import Pan123Adapter

    # 1. B-11: 天翼子目录收到 InvalidSessionKey 必返非 0 错码，绝不返 code=0 伪空
    c189 = Cloud189Adapter.__new__(Cloud189Adapter)
    c189._ensure_login = lambda: None
    c189._request_json = lambda *a, **kw: {"res_code": "InvalidSessionKey", "res_message": "expired"}
    res_189_err = c189.ls_dir("123456")
    assert res_189_err["code"] != 0

    # 2. B-12: 天翼根目录 "-11" 必传 pageNum 且正常拉取第 2 页
    seen_pages: list[int] = []

    def _mock_189_root(method, url, params=None, **kw):
        p = int((params or {}).get("pageNum") or 0)
        seen_pages.append(p)
        if p == 1:
            return {
                "res_code": 0,
                "recordCount": 62,
                "pageSize": 60,
                "pageNum": 1,
                "data": [{"fileId": f"f{i}", "fileName": f"Dir{i}", "isFolder": True} for i in range(60)],
            }
        return {
            "res_code": 0,
            "recordCount": 62,
            "pageSize": 60,
            "pageNum": 2,
            "data": [
                {"fileId": "f60", "fileName": "Dir60", "isFolder": True},
                {"fileId": "f61", "fileName": "Dir61", "isFolder": True},
            ],
        }

    c189._request_json = _mock_189_root
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    res_189_root = c189.ls_dir("-11")
    assert res_189_root["code"] == 0
    assert seen_pages == [1, 2]
    assert len(res_189_root["data"]["list"]) == 62

    # 3. B-13: 百度第 2 页遇错必返非 0 错码，严禁静默截断返 code=0
    ba = BaiduAdapter.__new__(BaiduAdapter)
    ba._session = object()
    ba._resolve_fid_to_path = lambda fid: "/Media"
    ba._api_list = lambda path, page=1, num=1000: (
        {"errno": 0, "list": [{"fs_id": i, "path": f"/Media/f{i}.mkv", "isdir": 0, "size": 10} for i in range(int(num or 1000))]}
        if page == 1
        else {"errno": -6, "errmsg": "auth failed"}
    )
    res_ba = ba.ls_dir("/Media")
    assert res_ba["code"] == -6

    # 4. B-13: 123 云盘第 2 页遇错必返非 0 错码
    p123 = Pan123Adapter.__new__(Pan123Adapter)
    p123._debug = False
    p123._ensure_login = lambda: True
    p123._request = lambda method, path, params=None, **kw: (
        {
            "code": 0,
            "data": {
                "InfoList": [{"FileId": 1, "FileName": "a.mkv", "Type": 0, "Size": 100}],
                "Next": "cursor_page_2",
            },
        }
        if str((params or {}).get("Page")) == "1"
        else {"code": 429, "message": "rate limited"}
    )
    res_123 = p123.ls_dir("0")
    assert res_123["code"] == 429

    # 5. B-15 & M-28: 光鸭 _is_success 优先拦截显式错误码；_task_is_done 不因外层 message="success" 误判完成
    assert _is_success({"code": 40001, "data": {}}) is False
    assert _is_success({"code": 0, "data": {}}) is True
    gy = GuangyaAdapter.__new__(GuangyaAdapter)
    assert gy._task_is_done({"code": 0, "message": "success", "data": {"status": 1}}) is False
    assert gy._task_is_done({"code": 0, "message": "ok", "data": {"status": 2}}) is True


def test_p1_4_cloud115_upload_203_and_size_guard_and_other_uploaders(monkeypatch):
    from app.services import cloud115_upload, cloud139_upload, cloud189_upload

    # 1. B-14: 115 上传拒收 HTTP 203 及 XML <Error> 回调失败体，且拒收缺 file_id/pick_code 的 JSON
    fake_203 = SimpleNamespace(
        status_code=203,
        text='<?xml version="1.0" encoding="UTF-8"?><Error><Code>CallbackFailed</Code></Error>',
    )
    monkeypatch.setattr(cloud115_upload.requests, "put", lambda *a, **kw: fake_203)
    with pytest.raises(cloud115_upload.Cloud115UploadError):
        cloud115_upload._oss_put_single(
            endpoint="oss-cn-shenzhen.aliyuncs.com",
            bucket="b",
            object_key="k",
            payload=b"hello",
            oss_token={"AccessKeyID": "ak", "AccessKeySecret": "sk", "SecurityToken": "st"},
            callback_headers={},
        )

    fake_empty_json = SimpleNamespace(status_code=200, text='{"state": true, "data": {}}')
    with pytest.raises(cloud115_upload.Cloud115UploadError):
        cloud115_upload._parse_115_callback_result(fake_empty_json)

    # 2. M-29: cloud189_upload _RSA_KEY_CACHE 为 WeakKeyDictionary，且 cloud139_upload 覆盖冲突检 rename 错码
    assert isinstance(cloud189_upload._RSA_KEY_CACHE, weakref.WeakKeyDictionary)

    class _FailRename139Adapter:
        def ls_dir(self, parent_fid, max_items=0):
            return {"code": 0, "data": {"list": [{"fid": "old1", "file_name": "a.mkv"}]}}

        def delete(self, fids):
            return {"code": 0}

        def rename(self, fid, new_name):
            return {"code": 500, "message": "rename failed"}

    ok_139 = cloud139_upload._cleanup_overwrite_conflict(
        _FailRename139Adapter(),
        parent_fid="/",
        desired_name="a.mkv",
        new_file_id="new1",
        actual_name="a(1).mkv",
    )
    assert ok_139 is False


def test_p1_4_adapter_factory_cache_xunlei_139_cst_baidu_uc_quark():
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.adapters.aliyun_adapter import AliyunAdapter
    from app.extensions.adapters.baidu_adapter import BaiduAdapter
    from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
    from app.extensions.adapters.pan123_adapter import Pan123Adapter
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.extensions.adapters.uc_adapter import UCAdapter
    from app.extensions.adapters.xunlei_adapter import XunleiAdapter

    # 1. M-26: AdapterFactory 元组缓存键支持含 ':' 的账号名精准清理
    AdapterFactory.clear_cache()
    key = AdapterFactory._make_cache_key("quark", {"cookie": "x"}, "nas:quark:1")
    assert isinstance(key, tuple) and key[0] == "quark" and key[1] == "nas:quark:1"
    AdapterFactory._instance_cache[key] = object()
    removed = AdapterFactory.clear_cache(drive_type="quark", account_name="nas:quark:1")
    assert removed == 1

    # 2. M-27: 115 / 百度 仅通过 config 传 cookie 时仍正确初始化 session；天翼不硬写 headers["Cookie"]
    ad115 = Cloud115Adapter(cookie="", config={"cookie": "UID=123; CID=456"})
    assert ad115.auth_session.cookies.get("UID") == "123"
    adbd = BaiduAdapter(cookie="", config={"cookie": "BDUSS=xyz; STOKEN=uvw"})
    assert adbd._session is not None and adbd._bduss == "xyz"

    # 3. M-28: 迅雷删除语义 permanent，阿里/百度/123/移动为 recycle
    assert XunleiAdapter.delete_semantics == "permanent"
    assert AliyunAdapter.delete_semantics == "recycle"
    assert BaiduAdapter.delete_semantics == "recycle"
    assert Pan123Adapter.delete_semantics == "recycle"
    assert Cloud139Adapter.delete_semantics == "recycle"

    # 4. M-28: 移动 CST 时区（与 UTC+8 偏差 < 60s，绝非 UTC+16）与 query_task 异常不假成功
    cst_str = Cloud139Adapter._format_datetime_cst()
    parsed_cst = datetime.strptime(cst_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(timedelta(hours=8)))
    now_cst = datetime.now(timezone(timedelta(hours=8)))
    assert abs((now_cst - parsed_cst).total_seconds()) < 60.0

    c139 = Cloud139Adapter.__new__(Cloud139Adapter)
    c139._personal_kd_post = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("network down"))
    qt_139 = c139.query_task("task-123")
    assert qt_139["code"] != 0

    # 5. M-28: 百度 _resolve_fid_to_path 未找到抛 FileNotFoundError，绝不返 "/"
    ba_nf = BaiduAdapter.__new__(BaiduAdapter)
    ba_nf._session = object()
    ba_nf._api_list = lambda path: {"errno": 0, "list": []}
    with pytest.raises(FileNotFoundError):
        ba_nf._resolve_fid_to_path("999999999")

    # 6. M-30: 夸克/UC TV 刷新 URL 为 HTTPS；BaseCloudDriveAdapter._request_with_retry 默认 throttle=True
    assert QuarkAdapter.TV_CODE_API_BASE_URL.startswith("https://")
    assert UCAdapter.TV_CODE_API_BASE_URL.startswith("https://")
    sig_retry = inspect.signature(BaseCloudDriveAdapter._request_with_retry)
    assert sig_retry.parameters["throttle"].default is True


def test_p1_r1_visited_shards_ordered_rehash_and_cross_signature_isolation(tmp_path, monkeypatch):
    """P1-R1: 26,000 条 set 扩容/重排二次存读零丢失、跨签名绝不复用旧分片、保序 dict 验证。"""
    from app.services import drive_account_lsdir_scan as scan_mod
    from app.services import drive_account_lsdir_static_state as st_mod

    state_dir = tmp_path / "p1_r1_state"
    monkeypatch.setattr(st_mod, "resolve_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))

    # 1. 源码断言：目录扫盘目标准备（薄拆后位于 scan_checkpoint_state）使用保序 dict 而非无序 set
    from app.services.lsdir_engine.scan_checkpoint_state import prepare_scan_targets_and_checkpoints

    scan_src = inspect.getsource(prepare_scan_targets_and_checkpoints)
    assert "visited_paths: dict[tuple[str, bool], None] = {}" in scan_src

    # 2. PoC-1a：模拟 12,000 -> 26,000 且顺序发生剧烈重排（类似 set 扩容重哈希）后二次保存断点
    s1 = {f"/media/d{i}" for i in range(12000)}
    st_mod.save_lsdir_scan_checkpoint(
        901,
        "quark",
        base_path="/media",
        signature="sig-a",
        pending_queue=[{"fid": "q1", "full_path": "/media/next", "recursive": True, "is_static": False}],
        visited_keys=[[p, False] for p in s1],
        scanned_dirs=12000,
        cached_items=12000,
    )

    s2 = set(s1)
    s2.update(f"/media/d{i}" for i in range(12000, 26000))
    # 刻意逆序打乱前 10,000 片内容，验证仅内容 sha256 一致才跳过重写
    shuffled_26k = [[p, False] for p in sorted(s2, reverse=True)]
    saved2 = st_mod.save_lsdir_scan_checkpoint(
        901,
        "quark",
        base_path="/media",
        signature="sig-a",
        pending_queue=[{"fid": "q2", "full_path": "/media/next2", "recursive": True, "is_static": False}],
        visited_keys=shuffled_26k,
        scanned_dirs=26000,
        cached_items=26000,
    )
    assert len((saved2.get("checkpoint") or {}).get("visited_shard_hashes") or {}) == 3

    cp_loaded = st_mod.load_lsdir_scan_checkpoint(901, "quark", base_path="/media", signature="sig-a")
    assert cp_loaded is not None
    loaded_paths = [row[0] for row in cp_loaded["visited_keys"]]
    assert len(loaded_paths) == 26000
    assert len(set(loaded_paths)) == 26000
    assert set(loaded_paths) == s2

    # 3. PoC-1b：切换 base_path="/newroot"（新签名）保存 12,000 条，绝不混入旧 /media 的 shard_0
    new_12k = [[f"/newroot/n{i}", False] for i in range(12000)]
    st_mod.save_lsdir_scan_checkpoint(
        901,
        "quark",
        base_path="/newroot",
        signature="sig-b",
        pending_queue=[{"fid": "q3", "full_path": "/newroot/sub", "recursive": True, "is_static": False}],
        visited_keys=new_12k,
        scanned_dirs=12000,
        cached_items=12000,
    )
    cp_new = st_mod.load_lsdir_scan_checkpoint(901, "quark", base_path="/newroot", signature="sig-b")
    assert cp_new is not None
    new_paths = [row[0] for row in cp_new["visited_keys"]]
    assert len(new_paths) == 12000
    assert all(p.startswith("/newroot/") for p in new_paths)


def test_p1_r2_r3_r4_r7_quark_401_snapshot_139_filetype0_guangya_bool_baidu_invalid_fid():
    """P1-R2/R3/R4/R7: 夸克并发 401 token 快照、移动 fileType=0、光鸭 bool/dict result、百度非法 fid 拒返根。"""
    from app.extensions.adapters.baidu_adapter import BaiduAdapter
    from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
    from app.extensions.adapters.guangya_adapter import _has_explicit_failure, _is_success
    from app.extensions.adapters.quark_adapter import QuarkAdapter

    # 1. P1-R2 (PoC-2): 夸克并发 401——请求发出时 access_token=OLD_AT，在途期间被线程 B 改成 NEW_AT_FROM_B，
    # 收到 401 后传入 _refresh_tv_token_once 的 expected_old_access_token 必须是 OLD_AT
    qk = QuarkAdapter.__new__(QuarkAdapter)
    qk.cookie = ""
    qk.mparam = None
    qk.device_id = "dev1"
    qk.query_token = ""
    qk.access_token = "OLD_AT"
    qk.refresh_token = "OLD_RT"
    qk.RETRY_BACKOFF_SECONDS = (0.0,)
    qk.RETRYABLE_BUSINESS_CODES = ()
    qk.last_init_error = None
    seen_expected_old: list[str] = []
    seen_auth_headers: list[str] = []

    def _mock_req(method, url, headers=None, **kw):
        seen_auth_headers.append(str((headers or {}).get("Authorization") or ""))
        if len(seen_auth_headers) == 1:
            # 模拟并发线程 B 在途期间把 self.access_token 更新成新值
            qk.access_token = "NEW_AT_FROM_B"
            return SimpleNamespace(status_code=401, json=lambda: {"code": 401, "message": "expired"})
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": {"ok": 1}})

    def _mock_refresh(*, expected_old_access_token=""):
        seen_expected_old.append(expected_old_access_token)
        # 因为 expected_old_access_token ("OLD_AT") != self.access_token ("NEW_AT_FROM_B")，双检命中不重复换票

    qk._request_with_retry = _mock_req
    qk._refresh_tv_token_once = _mock_refresh
    resp = qk._send_request("GET", "https://drive-pc.quark.cn/1/clouddrive/file", headers={"Authorization": "Bearer OLD_AT"})
    assert resp.status_code == 200
    assert seen_expected_old == ["OLD_AT"]
    assert seen_auth_headers == ["Bearer OLD_AT", "Bearer NEW_AT_FROM_B"]

    # 2. P1-R3 (PoC-8a): 移动云盘整数 fileType=0 必识别为目录 (dir=True)，fileType=1 必为文件 (dir=False)
    c139 = Cloud139Adapter.__new__(Cloud139Adapter)
    c139._list_disk_dir = lambda parent_file_id, cursor=None: {
        "items": [
            {"fileId": "d2", "name": "TV", "fileType": 0, "size": 0},
            {"fileId": "f2", "name": "ep1.mkv", "fileType": 1, "size": 2048},
            {"fileId": "d3", "name": "Movies", "fileType": "", "isFolder": True, "size": 0},
        ]
    }
    res_139 = c139.ls_dir("/")
    assert res_139["code"] == 0
    by_fid = {row["fid"]: row for row in res_139["data"]["list"]}
    assert by_fid["d2"]["dir"] is True
    assert by_fid["f2"]["dir"] is False
    assert by_fid["d3"]["dir"] is True

    # 3. P1-R4 (PoC-3): 光鸭 bool 优先于 int 判定，且 result=dict/list 业务载荷不误拒
    assert _is_success({"status": False}) is False
    assert _is_success({"result": False}) is False
    assert _is_success({"code": False}) is False
    assert _has_explicit_failure({"status": False}) is True
    assert _has_explicit_failure({"result": False}) is True
    assert _has_explicit_failure({"code": False}) is True
    assert _is_success({"status": True}) is True
    assert _is_success({"code": 0, "result": {"list": [{"id": 1}]}}) is True
    assert _has_explicit_failure({"code": 0, "result": {"list": [{"id": 1}]}}) is False
    assert _is_success({"code": 40001, "result": {"list": []}}) is False

    # 4. P1-R7: 百度 _resolve_fid_to_path 对非法非数字非 "/" 的 fid 抛 ValueError；未初始化 _session 抛 FileNotFoundError
    ba = BaiduAdapter.__new__(BaiduAdapter)
    ba._session = object()
    with pytest.raises(ValueError):
        ba._resolve_fid_to_path("bad_fid")
    ba._session = None
    with pytest.raises(FileNotFoundError):
        ba._resolve_fid_to_path("123456")


def test_p1_r5_r6_r7_scan_reinit_lock_timeout_batch_cancel_and_dead_timer(monkeypatch):
    """P1-R5/R6/R7: 扫盘锁超时不撞 init 并替换本地 adapter、批量刷新取消态为 cancelled、死定时器允许重建重试。"""
    from contextlib import contextmanager
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.runtime import adapter_credential_store as cred_store
    from app.services import cache_freshness_coordinator as cfc
    from app.services import drive_account_lsdir_scan as scan_mod

    # 1. P1-R5 (PoC-5): 锁超时 (__lock_timeout__=True) 严禁调旧 adapter.init()；基于最新 DB 凭据重建并替换本地 adapter 重试
    init_calls: list[str] = []
    rebuilt_calls: list[dict] = []

    class _StaleAdapter:
        account_name = "quark_r5"

        def get_fids(self, paths):
            return [{"file_path": p, "fid": "f_root"} for p in paths]

        def ls_dir(self, fid, max_items=0):
            raise RuntimeError("401 unauthorized token expired")

        def init(self):
            init_calls.append("stale.init")
            return True

    class _FreshAdapter:
        account_name = "quark_r5"

        def ls_dir(self, fid, max_items=0):
            return {"code": 0, "data": {"list": []}}

        def init(self):
            init_calls.append("fresh.init")
            return True

    @contextmanager
    def _fake_lock_timeout(dt, name, wait_seconds=10.0):
        yield {"__lock_timeout__": True, "cookie": "FRESH_COOKIE=1"}

    def _fake_create(dt, cookie, config=None, account_name=None):
        rebuilt_calls.append({"dt": dt, "config": dict(config or {}), "account_name": account_name})
        return _FreshAdapter()

    monkeypatch.setattr(cred_store, "token_refresh_lock_context", _fake_lock_timeout)
    monkeypatch.setattr(AdapterFactory, "clear_cache", classmethod(lambda cls, **kw: 0))
    monkeypatch.setattr(AdapterFactory, "create_adapter", classmethod(lambda cls, *a, **kw: _fake_create(*a, **kw)))
    monkeypatch.setattr(scan_mod, "_wait_for_account_rate_limit", lambda *a, **kw: True)
    monkeypatch.setattr(scan_mod, "_with_lock_retry", lambda fn, *a, **kw: [])

    st = scan_mod._refresh_account_paths(
        account_id=808,
        drive_type="quark",
        adapter=_StaleAdapter(),
        target_paths=[scan_mod.TargetPathSpec(full_path="/Media", recursive=False)],
        lsdir_scope={},
        account_name="quark_r5",
    )
    assert init_calls == []
    assert len(rebuilt_calls) == 1
    assert "__lock_timeout__" not in rebuilt_calls[0]["config"]
    assert st.failed_dirs == 0 and st.scanned_dirs == 1

    # 2. P1-R6 (PoC-4): 批量刷新被取消时以 status="cancelled", stage="cancelled" 结束而非 completed
    finished_kwargs: dict = {}

    class _FakeJobCtx:
        cancelled = True

        def update(self, **kw):
            pass

        def finish(self, **kw):
            finished_kwargs.update(kw)

    scan_mod.execute_batch_lsdir_cache_refresh_plan(
        [(1, "acc1", ["/Media"]), (2, "acc2", ["/TV"])],
        job_ctx=_FakeJobCtx(),
    )
    assert finished_kwargs.get("status") == "cancelled"
    assert finished_kwargs.get("stage") == "cancelled"

    # 3. P1-R7: _DEBOUNCE_TIMERS 存在已死亡定时器时，_requeue_failed_dirty_paths 必重建新活定时器
    cfc.reset_coordinator_state()
    try:
        dead_timer = threading.Timer(60.0, lambda: None)  # 未 start -> is_alive() is False
        assert dead_timer.is_alive() is False
        with cfc._LOCK:
            cfc._DEBOUNCE_TIMERS[555] = dead_timer
        cfc._requeue_failed_dirty_paths(555, ["/tv/ep1"], source="test_dead_timer")
        new_timer = cfc._DEBOUNCE_TIMERS.get(555)
        assert new_timer is not None and new_timer is not dead_timer and new_timer.is_alive() is True
    finally:
        cfc.reset_coordinator_state()
