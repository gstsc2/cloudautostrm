"""v2.52.0: 百万级流式分批 + 有界并发 `.strm` 落盘引擎回归、安全护栏与吞吐测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import tracemalloc

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl302_strm
from app.services.dl302_settings import update_dl302_setting
from app.services.dl302_strm_parts import streaming_writer


@pytest.fixture()
def iso_db(tmp_path: Path):
    db_file = tmp_path / "v2520_strm_stream.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _seed_account(
    db,
    *,
    name: str,
    drive_type: str = "115",
    scan_path: str = "/Emby",
    priority: int = 10,
    output_subdir: str = "",
) -> DriveAccount:
    cfg = {
        "cookie": "UID=1001_A1; CID=cid1; SEID=seid1",
        "302_path": scan_path,
        "strm_scan_path": scan_path,
    }
    if output_subdir:
        cfg["strm_output_subdir"] = output_subdir
    acc = DriveAccount(
        name=name,
        drive_type=drive_type,
        cookie="UID=1001_A1; CID=cid1; SEID=seid1",
        enabled=True,
        priority=priority,
        runtime_status="active",
        config_json=json.dumps(cfg, ensure_ascii=False),
    )
    db.add(acc)
    db.flush()
    return acc


def test_v2520_concurrent_chunked_write_warm_diff_and_prewarm_cap(tmp_path: Path):
    """验证分块并发冷写（2500 文件 / 8 线程）、URL 预热采样上限防 OOM、哈希热跳过与局部变更自愈。"""
    strm_root = tmp_path / "strm_2500"
    total = 2500
    items = [
        (f"Series_{i // 10:03d}/Season 01/S01E{(i % 10) + 1:02d}.strm", f"http://127.0.0.1:5116/dl2/115/Series_{i // 10:03d}/ep{i}.mkv")
        for i in range(total)
    ]

    progress_events: list[tuple[int, int]] = []
    hb_counts: list[int] = []

    res_cold = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="independent",
        entries=iter(items),
        prune_orphans=True,
        total_hint=total,
        max_workers=8,
        chunk_size=500,
        progress_cb=lambda d, t, _p: progress_events.append((d, t)),
        heartbeat_cb=lambda d: hb_counts.append(d),
    )
    assert res_cold["streaming_mode"] is True
    assert res_cold["write_workers"] == 8
    assert res_cold["chunks_processed"] == 5
    assert res_cold["candidates"] == total
    assert res_cold["added_files"] == total
    assert res_cold["updated_files"] == 0
    assert res_cold["unchanged_files"] == 0
    assert res_cold["generated_files"] == total
    assert res_cold["skipped_os_errors"] == 0
    assert res_cold["write_rate_per_sec"] > 0
    # 预热 URL 列表必须封顶（防百万文件冷生成时撑爆内存），但计数精确
    assert len(res_cold["all_urls"]) == streaming_writer._MAX_COLLECTED_PREWARM_URLS
    assert len(res_cold["changed_urls"]) == streaming_writer._MAX_COLLECTED_PREWARM_URLS
    assert len(hb_counts) == 5
    assert progress_events[-1] == (total, total)

    # 抽检落盘内容与紧凑原子清单
    sample_file = strm_root / "Series_042" / "Season 01" / "S01E03.strm"
    assert sample_file.read_text(encoding="utf-8") == "http://127.0.0.1:5116/dl2/115/Series_042/ep422.mkv"
    manifest_raw = (strm_root / ".dl302_strm_manifest_independent.json").read_text(encoding="utf-8")
    assert len(json.loads(manifest_raw)) == total
    hashes_raw = (strm_root / ".dl302_strm_hashes_independent.json").read_text(encoding="utf-8")
    assert len(json.loads(hashes_raw)) == total

    # 二次热跑：100% 命中 lstat + 哈希快路径
    res_warm = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="independent",
        entries=iter(items),
        prune_orphans=True,
        total_hint=total,
        max_workers=8,
        chunk_size=500,
    )
    assert res_warm["unchanged_files"] == total
    assert res_warm["added_files"] == 0
    assert res_warm["updated_files"] == 0
    assert res_warm["removed_files"] == 0

    # 局部变动：删除 5 个磁盘文件（触发自愈）、改 10 个 URL、新增 15 个、裁掉 20 个孤儿
    for k in range(5):
        p = strm_root / f"Series_{k // 10:03d}" / "Season 01" / f"S01E{(k % 10) + 1:02d}.strm"
        p.unlink()
    mutated = list(items[:-20])
    for k in range(10, 20):
        rel_k, url_k = mutated[k]
        mutated[k] = (rel_k, url_k + "?v=2")
    for k in range(15):
        mutated.append((f"NewMovies/Movie_{k:02d}.strm", f"http://127.0.0.1:5116/dl2/115/NewMovies/m{k}.mkv"))

    res_mut = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="independent",
        entries=iter(mutated),
        prune_orphans=True,
        max_workers=8,
        chunk_size=500,
    )
    assert res_mut["added_files"] == 20  # 15 新增 + 5 手删自愈
    assert res_mut["updated_files"] == 10
    assert res_mut["removed_files"] == 20
    assert res_mut["unchanged_files"] == total - 20 - 10 - 5
    assert res_mut["generated_files"] == len(mutated)


def test_v2520_path_traversal_and_symlink_escape_blocked(tmp_path: Path):
    """验证 `..` 路径穿越、逃逸父目录符号链接（mkdir 前拦截）与逃逸文件符号链接全部被阻断。"""
    strm_root = tmp_path / "strm_safe"
    strm_root.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("DO_NOT_OVERWRITE", encoding="utf-8")

    # 1. `..` 路径穿越（既不逃出 root，也不落入 root 根下）
    tree = {
        "../../escape.strm": "http://127.0.0.1/dl/evil",
        "movies/../../escape2.strm": "http://127.0.0.1/dl/evil2",
        "movies/safe.strm": "http://127.0.0.1/dl/safe.mkv",
    }

    # 2. 若平台允许创建符号链接，同时验证父目录 symlink 逃逸与文件 symlink 逃逸
    symlink_supported = False
    try:
        (strm_root / "evil_parent_link").symlink_to(outside_dir, target_is_directory=True)
        (strm_root / "movies").mkdir(parents=True, exist_ok=True)
        (strm_root / "movies" / "evil_file_link.strm").symlink_to(outside_file)
        symlink_supported = True
    except (OSError, NotImplementedError):
        symlink_supported = False

    if symlink_supported:
        tree["evil_parent_link/nested/pwn.strm"] = "http://127.0.0.1/dl/pwn1"
        tree["movies/evil_file_link.strm"] = "http://127.0.0.1/dl/pwn2"

    res = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="auto",
        tree=tree,
        prune_orphans=False,
        max_workers=4,
    )
    assert res["generated_files"] == 1
    assert (strm_root / "movies" / "safe.strm").is_file()
    assert not (tmp_path / "escape.strm").exists()
    assert not (strm_root / "escape.strm").exists()
    assert not (strm_root / "escape2.strm").exists()
    if symlink_supported:
        assert not (outside_dir / "nested").exists()
        assert outside_file.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"


def test_v2520_mid_write_cancel_preserves_manifest_and_forbids_prune(tmp_path: Path):
    """验证写盘中途触发 cancel_event 安全暂停：禁删孤儿、保留已写清单，续跑命中哈希跳过。"""
    strm_root = tmp_path / "strm_cancel"
    # 预先落地一个老文件，确保中途暂停绝不删孤儿
    old_res = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="independent",
        tree={"legacy/old_keep.strm": "http://127.0.0.1/dl2/115/old.mkv"},
        prune_orphans=False,
    )
    assert old_res["added_files"] == 1

    items = [(f"batch/f_{i:04d}.strm", f"http://127.0.0.1/dl2/115/f_{i:04d}.mkv") for i in range(400)]
    cancel_ev = threading.Event()

    def _cancel_after_first_chunk(done: int, _tot: int, _rel: str) -> None:
        if done >= 100:
            cancel_ev.set()

    paused_res = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="independent",
        entries=iter(items),
        prune_orphans=True,
        cancel_event=cancel_ev,
        chunk_size=100,
        max_workers=4,
        progress_cb=_cancel_after_first_chunk,
    )
    assert paused_res["cancelled"] is True
    assert paused_res["removed_files"] == 0
    assert paused_res["added_files"] == 100
    assert (strm_root / "legacy" / "old_keep.strm").is_file()

    # 下次完整运行：前 100 个命中哈希快路径（unchanged），剩余 300 个补写，老孤儿才被正常清理
    resumed_res = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="independent",
        entries=iter(items),
        prune_orphans=True,
        chunk_size=100,
        max_workers=4,
    )
    assert resumed_res["cancelled"] is False
    assert resumed_res["unchanged_files"] == 100
    assert resumed_res["added_files"] == 300
    assert resumed_res["removed_files"] == 1
    assert not (strm_root / "legacy" / "old_keep.strm").exists()
    assert resumed_res["generated_files"] == 400


def test_v2520_streaming_rebuild_empty_cache_protection_and_subset_sync(
    iso_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证流式 rebuild / run_strm_sync 下的空缓存账号跨账保护与按账号子集同步零误删。"""
    strm_root = tmp_path / "strm_multi"
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    update_dl302_setting(
        iso_db,
        payload={
            "strm_enabled": True,
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
            "strm_mode": "independent",
            "strm_layout": "account",
        },
    )

    acc_a = _seed_account(iso_db, name="A115", drive_type="115", scan_path="/Emby", priority=10)
    acc_b = _seed_account(iso_db, name="B123", drive_type="123pan", scan_path="/Emby", priority=20)
    for idx in range(12):
        iso_db.add(
            DriveAccountLsdirCache(
                account_id=acc_a.id,
                drive_type="115",
                parent_fid="dir_movies",
                full_path=f"/Emby/Movies/M{idx:02d}.mkv",
                name=f"M{idx:02d}.mkv",
                is_dir=False,
                fid=f"fa{idx}",
                pick_code=f"pca{idx}",
                size=1024,
            )
        )
    # B123 故意保持缓存为空，模拟缓存重建空窗；同时在磁盘放好 B123 存量 .strm 与 A115 的一个旧孤儿
    b_keep = strm_root / "B123" / "Movies" / "KeepB.strm"
    b_keep.parent.mkdir(parents=True, exist_ok=True)
    b_keep.write_text("http://127.0.0.1:5116/dl2/123/Movies/KeepB.mkv", encoding="utf-8")
    a_orphan = strm_root / "A115" / "Movies" / "OldA.strm"
    a_orphan.parent.mkdir(parents=True, exist_ok=True)
    a_orphan.write_text("http://127.0.0.1:5116/dl2/115/Movies/OldA.mkv", encoding="utf-8")
    (strm_root / f"{dl302_strm._MANIFEST_PREFIX}independent.json").write_text(
        json.dumps(["B123/Movies/KeepB.strm", "A115/Movies/OldA.strm"], ensure_ascii=False),
        encoding="utf-8",
    )
    iso_db.commit()

    # 1. account 布局下流式 rebuild：B123 为空缓存受保护不删，A115 孤儿正常清理
    res_rebuild = dl302_strm.rebuild_dl302_strm(
        iso_db,
        trigger="test_v2520",
        prune_orphans=True,
        skip_post_hooks=True,
    )
    assert res_rebuild["ok"] is True
    assert res_rebuild["streaming_mode"] is True
    assert res_rebuild["added_files"] == 12
    assert res_rebuild["removed_files"] == 1
    assert b_keep.is_file()
    assert not a_orphan.exists()
    assert any(it["name"] == "B123" for it in res_rebuild["empty_cache_accounts"])

    # 2. 为 B123 补齐缓存后，按子集仅同步 A115，绝不误删 B123
    iso_db.add(
        DriveAccountLsdirCache(
            account_id=acc_b.id,
            drive_type="123pan",
            parent_fid="dir_movies_b",
            full_path="/Emby/Movies/KeepB.mkv",
            name="KeepB.mkv",
            is_dir=False,
            fid="fb1",
            size=2048,
        )
    )
    iso_db.commit()

    res_sub = dl302_strm.run_strm_sync(
        iso_db,
        mode="full",
        account_ids=[acc_a.id],
        refresh_first=False,
        prune_orphans=False,
        trigger="test_subset",
    )
    assert res_sub["ok"] is True
    assert res_sub["streaming_mode"] is True
    assert res_sub["candidates"] == 12
    assert b_keep.is_file()


def test_v2520_end_to_end_10k_streaming_sync_scale_and_memory(
    iso_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """端到端 10,000 文件数据库游标流式并发写盘压测：验证全流程正确性、热同步快路径与峰值内存受控。"""
    strm_root = tmp_path / "strm_10k"
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    update_dl302_setting(
        iso_db,
        payload={
            "strm_enabled": True,
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
            "strm_mode": "independent",
            "strm_layout": "flat",
            "strm_embed_fid_anchor": True,
        },
    )
    acc = _seed_account(iso_db, name="115大库", drive_type="115", scan_path="/Emby", priority=10)

    n_files = 10000
    rows = [
        {
            "account_id": acc.id,
            "drive_type": "115",
            "parent_fid": f"dir_{i // 50:03d}",
            "full_path": f"/Emby/Shows/Show_{i // 50:03d}/Season 01/S01E{(i % 50) + 1:02d}.mkv",
            "name": f"S01E{(i % 50) + 1:02d}.mkv",
            "is_dir": False,
            "fid": f"fid_{i}",
            "pick_code": f"pc_{i:06d}",
            "size": 4_000_000_000,
        }
        for i in range(n_files)
    ]
    iso_db.bulk_insert_mappings(DriveAccountLsdirCache, rows)
    iso_db.commit()

    tracemalloc.start()
    try:
        res1 = dl302_strm.run_strm_sync(
            iso_db,
            mode="full",
            refresh_first=False,
            prune_orphans=False,
            trigger="bench_10k_cold",
        )
        _, peak_cold = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert res1["ok"] is True
    assert res1["streaming_mode"] is True
    assert res1["candidates"] == n_files
    assert res1["added"] == n_files
    assert res1["total_files"] == n_files
    assert res1["write_rate_per_sec"] > 0
    # 10,000 文件冷流式落盘 Python 堆峰值远低于 64MB（不再整树+双份 URL 常驻）
    assert peak_cold < 64 * 1024 * 1024

    # 验证热增量重跑（10,000 项全部哈希跳过）
    res2 = dl302_strm.run_strm_sync(
        iso_db,
        mode="full",
        refresh_first=False,
        prune_orphans=False,
        trigger="bench_10k_warm",
    )
    assert res2["ok"] is True
    assert res2["unchanged"] == n_files
    assert res2["added"] == 0
    assert res2["updated"] == 0

    # 抽检含 HMAC 锚点的落盘文件内容
    sample = strm_root / "Shows" / "Show_100" / "Season 01" / "S01E01.strm"
    content = sample.read_text(encoding="utf-8")
    assert "/dl2/115/" in content
    assert "fid=fid_5000" in content
    assert "pc=pc_005000" in content
    assert "sig=" in content


def test_v2520_full_sync_pre_eta_and_live_eta_progress(
    iso_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证首次全量同步启动前 ETA 估算（冷库/已有缓存/断点续扫）及写盘阶段实时 eta_seconds 上报。"""
    from app.services.dl302_strm_parts import jobs as strm_jobs

    strm_root = tmp_path / "strm_eta"
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    update_dl302_setting(
        iso_db,
        payload={
            "strm_enabled": True,
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
            "strm_mode": "independent",
        },
    )
    acc = _seed_account(iso_db, name="115主盘", drive_type="115", scan_path="/Emby")
    iso_db.commit()

    # 1. 全新首次冷库（0 缓存）：返回透明参考档位，绝不虚构精确秒数
    est_cold = strm_jobs.estimate_full_sync_eta(iso_db, accounts=[acc], checkpoints=[])
    assert est_cold["is_first_full"] is True
    assert est_cold["basis"] == "cold_no_cache"
    assert est_cold["estimated_min_sec"] is None
    assert "115/百度" in est_cold["summary_text"]

    # 2. 有断点待续扫：给出明确区间估算
    est_cp = strm_jobs.estimate_full_sync_eta(
        iso_db,
        accounts=[acc],
        checkpoints=[{"account_id": acc.id, "pending_dirs": 120}],
    )
    assert est_cp["basis"] == "checkpoint"
    assert est_cp["estimated_min_sec"] is not None and est_cp["estimated_max_sec"] >= est_cp["estimated_min_sec"]
    assert "120" in est_cp["summary_text"]

    # 3. 写入缓存后：给出基于已有缓存的预计耗时，且运行中 progress_cb 持续携带 eta_seconds
    for i in range(60):
        iso_db.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="d0",
                full_path=f"/Emby/Movies/F{i:03d}.mkv",
                name=f"F{i:03d}.mkv",
                is_dir=False,
                fid=f"ef{i}",
                size=1024,
            )
        )
    iso_db.commit()

    est_cached = strm_jobs.estimate_full_sync_eta(iso_db, accounts=[acc], checkpoints=[])
    assert est_cached["basis"] == "cached_history"
    assert est_cached["cached_files"] == 60
    assert est_cached["estimated_min_sec"] is not None and est_cached["estimated_min_sec"] >= 2

    emitted: list[dict] = []
    res = dl302_strm.run_strm_sync(
        iso_db,
        mode="full",
        refresh_first=False,
        prune_orphans=False,
        trigger="test_eta",
        progress_cb=lambda p: emitted.append(dict(p)),
    )
    assert res["ok"] is True
    write_events = [e for e in emitted if e.get("stage") == "write_files"]
    assert write_events
    assert any("eta_seconds" in e for e in write_events)


def test_v2520_telegram_bot_db_lock_retry_and_humanized_error(monkeypatch: pytest.MonkeyPatch):
    """验证 Telegram 机器人写库重试覆盖 flush 阶段且本地 SQLite 锁竞争不再误报为出站代理故障。"""
    from sqlalchemy.exc import OperationalError

    from app.extensions.runtime import telegram_bot_manager as tbm
    from app.services.telegram_bot.config import humanize_telegram_error, is_telegram_local_db_error

    raw_lock = "(sqlite3.OperationalError) database is locked [SQL: UPDATE telegram_bot_states SET last_polled_at=?]"
    assert is_telegram_local_db_error(raw_lock) is True
    human = humanize_telegram_error(raw_lock)
    assert "本地数据库写入繁忙" in human
    assert "与出站代理无关" in human

    # 模拟前 2 次在 flush() 阶段就抛出 database is locked，第 3 次成功
    attempts_seen = {"n": 0, "commits": 0, "rollbacks": 0}

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def commit(self):
            attempts_seen["commits"] += 1

        def rollback(self):
            attempts_seen["rollbacks"] += 1

    monkeypatch.setattr(tbm, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(tbm.time, "sleep", lambda _s: None)

    def _flaky_op(_db):
        attempts_seen["n"] += 1
        if attempts_seen["n"] < 3:
            raise OperationalError("UPDATE telegram_bot_states", {}, Exception("database is locked"))
        return "ok"

    out = tbm._run_db_op_with_retry(_flaky_op, attempts=5, base_delay=0.01)
    assert out == "ok"
    assert attempts_seen["n"] == 3
    assert attempts_seen["rollbacks"] == 2
    assert attempts_seen["commits"] == 1


def test_v2520_submit_strm_rebuild_job_progress_and_coalesce(
    iso_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证配置变更触发的 submit_strm_rebuild_job 实时进度上报、单飞合并重跑及最终完成摘要。"""
    import threading
    import time

    from app.services.dl302_strm_parts import jobs as strm_jobs

    strm_root = tmp_path / "strm_rebuild_job"
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    update_dl302_setting(
        iso_db,
        payload={
            "strm_enabled": True,
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
            "strm_mode": "independent",
            "strm_layout": "account",
        },
    )
    acc = _seed_account(iso_db, name="115主盘", drive_type="115", scan_path="/Emby")
    for i in range(5):
        iso_db.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="115",
                parent_fid="d0",
                full_path=f"/Emby/Movies/M{i}.mkv",
                name=f"M{i}.mkv",
                is_dir=False,
                fid=f"rf{i}",
                size=2048,
            )
        )
    iso_db.commit()

    entered_first = threading.Event()
    allow_finish_first = threading.Event()
    calls = {"count": 0}

    class _DummySession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def commit(self):
            return None

    def _fake_rebuild(_db, *, progress_cb=None, **_kw):
        calls["count"] += 1
        round_no = calls["count"]
        if progress_cb is not None:
            progress_cb(2, 5, "115主盘/Movies/M1.strm")
        if round_no == 1:
            entered_first.set()
            allow_finish_first.wait(timeout=5.0)
        if progress_cb is not None:
            progress_cb(5, 5, "115主盘/Movies/M4.strm")
        return {
            "ok": True,
            "mode": "independent",
            "total_files": 5,
            "generated_files": 5,
            "added_files": 0,
            "updated_files": 5,
            "removed_files": 0,
            "unchanged_files": 0,
            "write_duration_ms": 120,
            "empty_cache_accounts": [],
            "message": "ok",
        }

    monkeypatch.setattr("app.db.session.SessionLocal", lambda: _DummySession())
    monkeypatch.setattr(dl302_strm, "rebuild_dl302_strm", _fake_rebuild)

    jid1 = strm_jobs.submit_strm_rebuild_job(iso_db, trigger="config_update")
    assert jid1.startswith("rb_")
    assert entered_first.wait(timeout=5.0)

    mid = strm_jobs.get_strm_sync_job(jid1)
    assert mid["ok"] is True
    assert mid["mode"] == "rebuild"
    assert mid["finished"] is False
    assert mid["write_done"] == 2
    assert mid["write_total"] == 5

    # 快速连改一次设置：应复用到同一个 job_id 并在本轮结束后自动按新配置补写第二轮
    jid2 = strm_jobs.submit_strm_rebuild_job(iso_db, trigger="config_update")
    assert jid2 == jid1

    allow_finish_first.set()
    deadline = time.monotonic() + 5.0
    final_snap = strm_jobs.get_strm_sync_job(jid1)
    while not final_snap.get("finished") and time.monotonic() < deadline:
        time.sleep(0.02)
        final_snap = strm_jobs.get_strm_sync_job(jid1)

    assert calls["count"] == 2
    assert final_snap["finished"] is True
    assert final_snap["status"] == "success"
    assert final_snap["percent"] == 100
    assert final_snap["write_done"] == 5
    assert "存量 .strm 重写完成" in final_snap["message"]


def test_v2520_patch_dl302_config_only_rebuilds_on_real_strm_value_change(
    iso_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证 PATCH /api/dl302/config 仅在 STRM 内容键发生真实值变化时提交后台重写作业，并返回 strm_rebuild_job_id。"""
    from types import SimpleNamespace

    from app.api.routes import dl302_settings as route_mod
    from app.core.settings import settings as app_settings
    from app.schemas.dl302_settings import DL302ConfigUpdateIn
    from app.services.dl302_strm_parts import jobs as strm_jobs

    strm_root = tmp_path / "strm_patch_diff"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    _seed_account(iso_db, name="115主盘-配置变更", drive_type="115", scan_path="/Emby")
    update_dl302_setting(
        iso_db,
        payload={
            "strm_enabled": True,
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
            "strm_mode": "independent",
            "strm_layout": "account",
            "strm_embed_fid_anchor": False,
        },
    )
    iso_db.commit()

    monkeypatch.setattr(app_settings, "environment", "production")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr("app.services.playback_sync.notify_playback_sync", lambda **_kw: None)
    monkeypatch.setattr(route_mod.audit, "write_audit_log", lambda *_a, **_kw: None)

    submitted: list[str] = []

    def _fake_submit(_db, *, trigger="config_update", persist_prefix_if_empty=True):
        submitted.append(f"{trigger}:{persist_prefix_if_empty}")
        return "rb_fakejob001"

    monkeypatch.setattr(strm_jobs, "submit_strm_rebuild_job", _fake_submit)

    fake_req = SimpleNamespace(headers={"user-agent": "pytest"}, client=SimpleNamespace(host="127.0.0.1"))
    fake_cur = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))

    # 1. 提交全量 STRM 字段但核心值未变（仅切换 strm_auto_refresh_media）-> 不应触发后台重写
    out_same = route_mod.patch_dl302_config(
        request=fake_req,  # type: ignore[arg-type]
        payload=DL302ConfigUpdateIn(
            strm_enabled=True,
            strm_mode="independent",
            strm_layout="account",
            strm_root_dir=str(strm_root),
            strm_prefix_url="http://127.0.0.1:5116",
            strm_include_cas_root_dir=False,
            strm_embed_fid_anchor=False,
            strm_mirror_sidecars=False,
            strm_auto_refresh_media=True,
            strm_source_priority="video_first",
        ),
        current=fake_cur,  # type: ignore[arg-type]
        db=iso_db,
    )
    assert out_same.strm_rebuild_job_id is None
    assert submitted == []

    # 2. 真正把 strm_layout 从 account 改为 flat -> 必须触发后台 0-API 重写并返回 job_id
    out_changed = route_mod.patch_dl302_config(
        request=fake_req,  # type: ignore[arg-type]
        payload=DL302ConfigUpdateIn(
            strm_enabled=True,
            strm_mode="independent",
            strm_layout="flat",
            strm_root_dir=str(strm_root),
            strm_prefix_url="http://127.0.0.1:5116",
            strm_include_cas_root_dir=False,
            strm_embed_fid_anchor=False,
            strm_mirror_sidecars=False,
            strm_auto_refresh_media=True,
            strm_source_priority="video_first",
        ),
        current=fake_cur,  # type: ignore[arg-type]
        db=iso_db,
    )
    assert out_changed.strm_rebuild_job_id == "rb_fakejob001"
    assert submitted == ["config_update:True"]


def test_v2520_nfo_work_group_dedup_and_flat_movie_safety(
    iso_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证作品目录聚合刮削：10 集同剧仅触发 1 次 TMDB 识别/详情/海报下载，且扁平电影目录互不混淆，续刮零重复请求。"""
    from types import SimpleNamespace

    from app.models.strm_scrape import StrmScrapeItem
    from app.services.media_post import nfo as nfo_service
    from app.services.monitor_organize import identify
    from app.services.strm_scrape import scraper as strm_scraper

    strm_root = tmp_path / "strm_nfo_batch"
    season_dir = strm_root / "Shows" / "庆余年 (2019)" / "Season 01"
    season_dir.mkdir(parents=True, exist_ok=True)
    for ep in range(1, 11):
        (season_dir / f"S01E{ep:02d}.strm").write_text(f"http://127.0.0.1:5116/dl2/115/s01e{ep:02d}.mkv\n", encoding="utf-8")
        iso_db.add(
            StrmScrapeItem(
                rel_path=f"Shows/庆余年 (2019)/Season 01/S01E{ep:02d}.strm",
                file_name=f"S01E{ep:02d}.strm",
                dir_rel="Shows/庆余年 (2019)/Season 01",
                media_type="tv",
                title="庆余年",
                year=2019,
                season=1,
                episode=ep,
                status="pending",
                locked=False,
                has_nfo=False,
                has_poster=False,
            )
        )

    flat_movies_dir = strm_root / "Movies"
    flat_movies_dir.mkdir(parents=True, exist_ok=True)
    for idx, fname in enumerate(["FilmA (2024).strm", "FilmB (2024).strm"], start=1):
        (flat_movies_dir / fname).write_text(f"http://127.0.0.1:5116/dl2/115/{fname}.mkv\n", encoding="utf-8")
        iso_db.add(
            StrmScrapeItem(
                rel_path=f"Movies/{fname}",
                file_name=fname,
                dir_rel="Movies",
                media_type="movie",
                title=f"Film{'A' if idx == 1 else 'B'}",
                year=2024,
                status="pending",
                locked=False,
                has_nfo=False,
                has_poster=False,
            )
        )
    iso_db.commit()

    counts = {"identify": 0, "detail": 0, "artwork": 0}

    def _fake_identify(_db, *, file_name="", parent_dir="", **_kw):
        counts["identify"] += 1
        if "庆余年" in parent_dir:
            return SimpleNamespace(media_type="tv", tmdb_id=95603, title="庆余年", year=2019, season=1, episode=1)
        if "FilmA" in file_name:
            return SimpleNamespace(media_type="movie", tmdb_id=10001, title="FilmA", year=2024, season=None, episode=None)
        return SimpleNamespace(media_type="movie", tmdb_id=10002, title="FilmB", year=2024, season=None, episode=None)

    def _fake_detail(_db, *, media_type, tmdb_id):
        counts["detail"] += 1
        if media_type == "tv":
            return (
                True,
                {
                    "id": tmdb_id,
                    "name": "庆余年",
                    "first_air_date": "2019-11-26",
                    "overview": "范闲故事",
                    "poster_path": "/qyn.jpg",
                    "seasons_full": [
                        {
                            "season_number": 1,
                            "episodes": [{"episode_number": i, "name": f"第{i}集", "air_date": "2019-11-26"} for i in range(1, 11)],
                        }
                    ],
                },
                [],
                [],
                None,
            )
        return (
            True,
            {"id": tmdb_id, "title": f"Movie-{tmdb_id}", "release_date": "2024-01-01", "overview": "desc", "poster_path": "/m.jpg"},
            [],
            [],
            None,
        )

    def _fake_artwork(dest_dir: Path, _details, **kw):
        counts["artwork"] += 1
        stem_prefix = str(kw.get("stem_prefix") or "").strip()
        poster_name = f"{stem_prefix}-poster.jpg" if stem_prefix else "poster.jpg"
        (dest_dir / poster_name).write_bytes(b"jpg")
        return {"downloaded": 1, "unchanged": 0, "failed": 0}

    monkeypatch.setattr(identify, "identify_file", _fake_identify)
    monkeypatch.setattr(strm_scraper, "get_tmdb_detail_cached", _fake_detail)
    monkeypatch.setattr(nfo_service, "download_artwork_for_dir", _fake_artwork)

    res1 = strm_scraper.scrape_items(
        iso_db,
        mode="missing_only",
        download_images=True,
        strm_root=str(strm_root),
        concurrency=2,
        tmdb_qps=12.0,
    )
    assert res1["ok"] is True
    assert res1["total"] == 12
    assert res1["scraped"] == 12
    assert res1["works_total"] == 3  # 1 TV show + 2 distinct flat movies
    # 核心：10 集同剧仅识别 1 次、取详情 1 次、下载海报 1 次；扁平多片目录各自落盘 <stem>-poster.jpg 防串联
    assert counts["identify"] == 3
    assert counts["detail"] == 3
    assert counts["artwork"] == 3
    assert (flat_movies_dir / "FilmA (2024)-poster.jpg").is_file()
    assert (flat_movies_dir / "FilmB (2024)-poster.jpg").is_file()
    assert (strm_root / "Shows" / "庆余年 (2019)" / "tvshow.nfo").is_file()
    for ep in range(1, 11):
        assert (season_dir / f"S01E{ep:02d}.nfo").is_file()

    # 二次 missing_only 续刮：12 项全部秒跳过，零 TMDB 请求
    counts["identify"] = 0
    counts["detail"] = 0
    res2 = strm_scraper.scrape_items(
        iso_db,
        mode="missing_only",
        download_images=True,
        strm_root=str(strm_root),
        concurrency=2,
    )
    assert res2["ok"] is True
    assert res2["skipped"] == 12
    assert res2["scraped"] == 0
    assert counts["identify"] == 0
    assert counts["detail"] == 0


def test_v2520_nfo_pacer_429_backoff_and_interruptible_stop():
    """验证 TMDB 令牌桶 429 自适应降半速冷却，且 stop_event 置位时毫秒级中断退出。"""
    import threading
    import time

    from app.services.strm_scrape.batch_engine import AdaptiveTmdbPacer

    events: list[tuple[float, float, int]] = []
    pacer = AdaptiveTmdbPacer(qps=6.0, min_qps=1.0, on_cooldown=lambda cd, eq, cnt: events.append((cd, eq, cnt)))
    stop_ev = threading.Event()
    assert pacer.wait_slot(stop_ev) is True

    pacer.notify_rate_limited(retry_after_sec=30.0)
    assert pacer.effective_qps == 3.0
    assert pacer.rate_limited_events == 1
    assert len(events) == 1

    # 处于 30s 冷却期间，stop_event 置位后应在 < 0.35s 内立刻唤醒返回 False
    def _stop_soon():
        time.sleep(0.05)
        stop_ev.set()

    t = threading.Thread(target=_stop_soon, daemon=True)
    t.start()
    t0 = time.monotonic()
    allowed = pacer.wait_slot(stop_ev)
    dt = time.monotonic() - t0
    t.join(timeout=1.0)
    assert allowed is False
    assert dt < 0.5


def test_v2520_nfo_async_job_pause_and_resume(
    iso_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证 submit_scrape_job 后台异步运行、安全暂停保留进度，以及再次启动 missing_only 从断点续刮。"""
    import threading
    import time
    from types import SimpleNamespace

    from sqlalchemy.orm import sessionmaker

    from app.models.strm_scrape import StrmScrapeItem
    from app.services.media_post import nfo as nfo_service
    from app.services.monitor_organize import identify
    from app.services.strm_scrape import scraper as strm_scraper

    strm_root = tmp_path / "strm_nfo_async"
    for i in range(1, 5):
        mdir = strm_root / f"Movie_{i} (2024)"
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / f"Movie_{i}.strm").write_text(f"http://127.0.0.1:5116/dl2/115/m{i}.mkv\n", encoding="utf-8")
        iso_db.add(
            StrmScrapeItem(
                rel_path=f"Movie_{i} (2024)/Movie_{i}.strm",
                file_name=f"Movie_{i}.strm",
                dir_rel=f"Movie_{i} (2024)",
                media_type="movie",
                title=f"Movie_{i}",
                year=2024,
                status="pending",
                locked=False,
                has_nfo=False,
                has_poster=False,
            )
        )
    iso_db.commit()

    iso_session_factory = sessionmaker(bind=iso_db.get_bind(), autocommit=False, autoflush=False)
    monkeypatch.setattr("app.db.session.SessionLocal", iso_session_factory)
    monkeypatch.setattr(strm_scraper, "resolve_strm_root", lambda _db, _r=None: strm_root)
    monkeypatch.setattr(nfo_service, "download_artwork_for_dir", lambda *_a, **_kw: {"downloaded": 0, "unchanged": 0, "failed": 0})

    paused_once = {"done": False}
    hit_first = threading.Event()

    def _fake_identify(_db, *, file_name="", **_kw):
        idx = int(file_name.split("_")[1].split(".")[0])
        if idx == 2 and not paused_once["done"]:
            paused_once["done"] = True
            hit_first.set()
            # 第 1 部已落盘，第 2 部刚开始时触发安全暂停：剩余 3 部暂停留待续刮
            strm_scraper.request_stop()
        return SimpleNamespace(media_type="movie", tmdb_id=20000 + idx, title=f"Movie_{idx}", year=2024, season=None, episode=None)

    monkeypatch.setattr(identify, "identify_file", _fake_identify)
    monkeypatch.setattr(
        strm_scraper,
        "get_tmdb_detail_cached",
        lambda _db, *, media_type, tmdb_id: (True, {"id": tmdb_id, "title": f"M{tmdb_id}", "release_date": "2024-01-01"}, [], [], None),
    )

    sub1 = strm_scraper.submit_scrape_job(mode="missing_only", download_images=False, concurrency=1, tmdb_qps=12.0)
    assert sub1["ok"] is True and sub1["async"] is True
    assert hit_first.wait(timeout=5.0)

    deadline = time.monotonic() + 5.0
    p1 = strm_scraper.get_progress()
    while p1.get("running") and time.monotonic() < deadline:
        time.sleep(0.02)
        p1 = strm_scraper.get_progress()

    assert p1["running"] is False
    assert p1["paused"] is True
    assert p1["stage"] == "paused"
    assert p1["scraped"] == 1

    # 从断点继续补全：第 1 部自动跳过，仅补齐剩余 3 部
    sub2 = strm_scraper.submit_scrape_job(mode="missing_only", download_images=False, concurrency=2, tmdb_qps=12.0)
    assert sub2["ok"] is True
    deadline = time.monotonic() + 5.0
    p2 = strm_scraper.get_progress()
    while p2.get("running") and time.monotonic() < deadline:
        time.sleep(0.02)
        p2 = strm_scraper.get_progress()

    assert p2["running"] is False
    assert p2["paused"] is False
    assert p2["stage"] == "done"
    assert p2["percent"] == 100
    assert p2["skipped"] == 1
    assert p2["scraped"] == 3


def test_strm_embed_fid_anchor_builtin_default_and_env_override(iso_db, monkeypatch: pytest.MonkeyPatch):
    """独立模式极速秒开锚点默认内建开启（忽略老用户库中历史落盘的 false），仅环境变量 STRM_EMBED_FID_ANCHOR=0 可应急关闭。"""
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config, update_dl302_setting

    monkeypatch.delenv("STRM_EMBED_FID_ANCHOR", raising=False)
    update_dl302_setting(
        iso_db,
        payload={
            "strm_mode": "independent",
            "strm_embed_fid_anchor": False,
        },
    )
    iso_db.commit()
    cfg_default = load_dl302_config(get_or_create_dl302_setting(iso_db))
    assert cfg_default["strm_embed_fid_anchor"] is True

    monkeypatch.setenv("STRM_EMBED_FID_ANCHOR", "0")
    cfg_disabled = load_dl302_config(get_or_create_dl302_setting(iso_db))
    assert cfg_disabled["strm_embed_fid_anchor"] is False

