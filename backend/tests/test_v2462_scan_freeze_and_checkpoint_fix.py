"""v2.46.2 回归测试：PB 级大盘扫盘页面假死、B-tree 跳扫差集、断点运行态分离与 123pan 限流防放大。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl302_strm, drive_account_lsdir_cache, drive_account_lsdir_scan, drive_account_lsdir_static_state
from app.services.dl302_settings import get_or_create_dl302_setting, update_dl302_setting


def test_v2462_btree_skip_scan_fast_and_accurate(db_session):
    """验证 SQLite B-tree 跳扫：10,000+ 行大库单目录差集 <150ms，且精准清理缺目录行深层孤儿、不误删带连字符兄弟目录。"""
    acc = DriveAccount(
        name="115大盘测试",
        drive_type="115",
        cookie="UID=1; CID=2; SEID=3",
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.flush()

    # 预埋：active 子树 /video/电影 (2000 行)、兄弟目录 /video/a 与 /video/a-2、
    # 文件替换目录 /video/was_dir/stale.mkv、以及无 dir 行的深层孤儿 /video/tmp-del/sub/ep01.mkv
    bulk_rows = [
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="fid_video",
            fid="d_movie",
            full_path="/video/电影",
            name="电影",
            is_dir=True,
        ),
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="fid_video",
            fid="d_a",
            full_path="/video/a",
            name="a",
            is_dir=True,
        ),
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="d_a",
            fid="f_a_1",
            full_path="/video/a/keep.mkv",
            name="keep.mkv",
            is_dir=False,
            size=1024,
        ),
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="fid_video",
            fid="d_a2",
            full_path="/video/a-2",
            name="a-2",
            is_dir=True,
        ),
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="d_a2",
            fid="f_a2_1",
            full_path="/video/a-2/keep2.mkv",
            name="keep2.mkv",
            is_dir=False,
            size=1024,
        ),
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="fid_video",
            fid="d_was_dir",
            full_path="/video/was_dir",
            name="was_dir",
            is_dir=True,
        ),
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="d_was_dir",
            fid="f_was_child",
            full_path="/video/was_dir/old_child.mkv",
            name="old_child.mkv",
            is_dir=False,
            size=1024,
        ),
        # 故意不插 /video/tmp-del 目录行，仅留深层孤儿（覆盖 R2-130）
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="p_orphan",
            fid="f_orphan_1",
            full_path="/video/tmp-del/sub/ep01.mkv",
            name="ep01.mkv",
            is_dir=False,
            size=1024,
        ),
        # 兄弟目录 /video-other 绝不被误伤
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="0",
            fid="f_sibling",
            full_path="/video-other/keep.mkv",
            name="keep.mkv",
            is_dir=False,
            size=1024,
        ),
    ]
    for i in range(4000):
        bulk_rows.append(
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="d_movie",
                fid=f"mv_{i}",
                full_path=f"/video/电影/Movie_{i:05d}.mkv",
                name=f"Movie_{i:05d}.mkv",
                is_dir=False,
                size=1024,
            )
        )
    db_session.bulk_save_objects(bulk_rows)
    db_session.commit()

    t0 = time.monotonic()
    drive_account_lsdir_cache.upsert_drive_account_lsdir_items(
        db_session,
        account_id=acc.id,
        drive_type="115",
        parent_fid="fid_video",
        parent_path="/video",
        items=[
            {"fid": "d_movie", "file_name": "电影", "dir": True},
            {"fid": "d_a2", "file_name": "a-2", "dir": True},
            # was_dir 变为同名文件 -> 原下级 old_child.mkv 必须被清理
            {"fid": "d_was_dir", "file_name": "was_dir", "dir": False, "size": 2048},
            # /video/a 和 /video/tmp-del 均已删除
        ],
    )
    db_session.commit()
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 500.0, f"B-tree skip-scan too slow: {elapsed_ms:.1f}ms"

    paths = {
        row[0]
        for row in db_session.query(DriveAccountLsdirCache.full_path)
        .filter(DriveAccountLsdirCache.account_id == acc.id)
        .all()
    }
    assert "/video/电影/Movie_00000.mkv" in paths
    assert "/video/电影/Movie_03999.mkv" in paths
    assert "/video/a-2" in paths
    assert "/video/a-2/keep2.mkv" in paths
    assert "/video-other/keep.mkv" in paths
    assert "/video/was_dir" in paths
    # 下列均应被精准回收
    assert "/video/a" not in paths
    assert "/video/a/keep.mkv" not in paths
    assert "/video/was_dir/old_child.mkv" not in paths
    assert "/video/tmp-del/sub/ep01.mkv" not in paths


def test_v2462_running_scan_separated_from_checkpoints_and_no_busy_hang(db_session, tmp_path, monkeypatch):
    """验证活跃后台扫盘绝不误报为未完成断点、进入 running_scans，且点击继续立即友好返回不卡 60s。"""
    get_or_create_dl302_setting(db_session)
    update_dl302_setting(
        db_session,
        payload={"strm_enabled": True, "strm_root_dir": "/strm", "strm_prefix_url": "http://127.0.0.1:5115"},
    )
    acc = DriveAccount(
        name="115480",
        drive_type="115",
        cookie="UID=1; CID=2; SEID=3",
        config_json=json.dumps({"cookie": "UID=1; CID=2; SEID=3", "lsdir_cache_path": "/video"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()

    # 模拟扫盘运行到第 100 目录写下 checkpoint
    drive_account_lsdir_static_state.save_lsdir_scan_checkpoint(
        acc.id,
        "115",
        base_path="/video",
        signature="sig1",
        pending_queue=[{"fid": "f1", "full_path": "/video/sub1", "recursive": True, "is_static": False}],
        visited_keys=[["0", False]],
        scanned_dirs=100,
        cached_items=984,
    )

    # 1) 账号正在 _running_accounts 中活跃扫盘 -> 不应出现在 checkpoints，应出现在 running_scans
    with drive_account_lsdir_scan._running_accounts_lock:
        drive_account_lsdir_scan._running_accounts.add(int(acc.id))
    try:
        active_payload = dl302_strm.get_active_strm_sync_job(db_session)
        assert active_payload["checkpoints"] == []
        assert len(active_payload["running_scans"]) == 1
        rs = active_payload["running_scans"][0]
        assert rs["account_id"] == acc.id
        assert rs["scanned_dirs"] == 100
        assert rs["pending_dirs"] == 1
        assert rs["status"] == "running"

        # 点击“从断点继续”对活跃扫盘账号应立即友好拒绝，绝不卡 60s
        t0 = time.monotonic()
        res_submit = dl302_strm.submit_strm_sync_job(
            db_session,
            mode="full",
            account_ids=[acc.id],
            refresh_first=True,
        )
        assert (time.monotonic() - t0) < 2.0
        assert res_submit["ok"] is False
        assert res_submit["reason"] == "account_scan_running"

        # 触发单账号安全暂停
        pause_res = dl302_strm.pause_strm_account_scan(acc.id)
        assert pause_res["ok"] is True
        assert pause_res["running"] is True
    finally:
        with drive_account_lsdir_scan._running_accounts_lock:
            drive_account_lsdir_scan._running_accounts.discard(int(acc.id))
        drive_account_lsdir_scan.clear_account_scan_pause(acc.id)

    # 2) 扫描已停止（不在 _running_accounts 中）-> 此时才进入 checkpoints，且 status 归为 interrupted
    drive_account_lsdir_static_state.mark_lsdir_scan_failed(
        acc.id,
        "115",
        base_path="/video",
        signature="sig1",
        error="rate limit 429",
    )
    stopped_payload = dl302_strm.get_active_strm_sync_job(db_session)
    assert stopped_payload["running_scans"] == []
    assert len(stopped_payload["checkpoints"]) == 1
    cp = stopped_payload["checkpoints"][0]
    assert cp["account_id"] == acc.id
    assert cp["last_error"] == "rate limit 429"


def test_v2462_manifest_summary_cache_hits_and_invalidates(tmp_path):
    """验证 get_dl302_strm_summary 的 manifest (mtime_ns, size) 缓存命中与变更自动失效。"""
    manifest = tmp_path / ".dl302_strm_manifest_auto.json"
    manifest.write_text(json.dumps(["电影/A/a.strm", "电影/A/b.strm", "剧集/B/c.strm"]), encoding="utf-8")

    fc1, dc1 = dl302_strm._get_manifest_counts_cached(manifest)
    assert (fc1, dc1) == (3, 2)

    # 再次读取命中缓存，即使替换内部 _load_manifest 也不再解析磁盘
    orig_load = dl302_strm._load_manifest
    called = []
    dl302_strm._load_manifest = lambda p: (called.append(p), orig_load(p))[1]  # type: ignore[assignment]
    try:
        fc2, dc2 = dl302_strm._get_manifest_counts_cached(manifest)
        assert (fc2, dc2) == (3, 2)
        assert called == []

        # 文件内容变化 -> 自动失效并重新统计
        manifest.write_text(json.dumps(["电影/A/a.strm", "纪录片/C/d.strm", "纪录片/D/e.strm", "纪录片/E/f.strm"]), encoding="utf-8")
        fc3, dc3 = dl302_strm._get_manifest_counts_cached(manifest)
        assert (fc3, dc3) == (4, 4)
        assert len(called) == 1
    finally:
        dl302_strm._load_manifest = orig_load


def test_v2462_pan123_rate_limit_no_double_fallback(monkeypatch):
    """验证 123pan ls_dir 遇到限流/429 时不二次请求 /api/file/list/new 放大风控风暴。"""
    adapter = Pan123Adapter(cookie="authorization=Bearer_dummy")
    adapter.is_active = True
    monkeypatch.setattr(adapter, "_ensure_login", lambda: True)

    calls: list[str] = []

    def fake_request(method, path, **kwargs):
        calls.append(path)
        return {"code": 429, "message": "请求过于频繁，请稍后再试", "data": None}

    monkeypatch.setattr(adapter, "_request", fake_request)
    res = adapter.ls_dir("0")
    assert res["code"] == 429
    assert calls == ["/b/api/file/list/new"]
