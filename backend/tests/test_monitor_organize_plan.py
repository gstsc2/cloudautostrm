"""计划表 / 执行链路的测试：用假适配器跑通 PLAN 验收里的 3 个样本。"""

from __future__ import annotations

from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import applier, runner, scanner

SOURCE_DIR = "/媒体/待整理"
TARGET_DIR = "/媒体/已整理"


def _build(adapter, paths: list[str]) -> None:
    for path in paths:
        adapter.add_file(path)


def _make_task(db, *, mode: str = "dry_run", target_root: str = TARGET_DIR) -> tuple[MonitorSource, MonitorOrganizeTask]:
    source = MonitorSource(
        name="待整理监控",
        account_name="quark",
        dir_path=SOURCE_DIR,
        recursive=True,
        poll_seconds=600,
        enabled=True,
    )
    db.add(source)
    db.flush()
    task = MonitorOrganizeTask(
        name="测试整理任务",
        source_id=source.id,
        target_root=target_root,
        mode=mode,
        conflict_policy="skip",
        use_tmdb=False,  # 单测不联网
        ai_enabled=False,
    )
    db.add(task)
    db.flush()
    return source, task


def test_dry_run_plan_matches_acceptance_samples(db_session, fake_adapter):
    """验收：3 个样本分别落到电影目录 / 剧集季目录 / 待确认。"""
    _build(
        fake_adapter,
        [
            f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv",
            f"{SOURCE_DIR}/TV/怪奇物语.S01E01.mkv",
            f"{SOURCE_DIR}/无法识别的孩子.mkv",
        ],
    )
    _source, task = _make_task(db_session)

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    assert run.status == "success"
    items = {item.origin_name: item for item in run.items}
    assert set(items) == {"驯龙高手.2010.1080p.mkv", "怪奇物语.S01E01.mkv", "无法识别的孩子.mkv"}

    movie = items["驯龙高手.2010.1080p.mkv"]
    assert movie.media_type == "movie"
    assert movie.status == "planned"
    assert movie.action == "move"
    assert movie.target_dir == "电影/外语电影/驯龙高手 (2010)"
    assert movie.target_name == "驯龙高手.2010.mkv"

    tv = items["怪奇物语.S01E01.mkv"]
    assert tv.media_type == "tv"
    assert tv.status == "planned"
    assert tv.target_dir == "电视剧/未分类/怪奇物语/Season 01"
    assert tv.target_name == "怪奇物语.S01E01.mkv"

    unknown = items["无法识别的孩子.mkv"]
    assert unknown.status == "needs_confirm"
    assert unknown.action == "none"
    assert unknown.target_dir is None

    # dry-run 不能碰网盘
    assert fake_adapter.calls == []


def test_dry_run_creates_file_records_with_fingerprint(db_session, fake_adapter):
    _build(fake_adapter, [f"{SOURCE_DIR}/TV/怪奇物语.S01E01.mkv"])
    source, task = _make_task(db_session)

    runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    records = db_session.query(MonitorFileRecord).filter(MonitorFileRecord.source_id == source.id).all()
    assert len(records) == 1
    record = records[0]
    assert record.name == "怪奇物语.S01E01.mkv"
    assert record.rel_path == "TV/怪奇物语.S01E01.mkv"
    assert record.parent_rel == "TV"
    assert record.fingerprint == f"{record.size}:{record.updated_at_raw}"
    assert record.status == "planned"


def test_rescan_is_idempotent(db_session, fake_adapter):
    """指纹没变时不重复生成计划；文件大小变了才重新进队列。"""
    path = f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv"
    _build(fake_adapter, [path])
    _source, task = _make_task(db_session)

    first = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert len(first.items) == 1

    # 第二次扫描：指纹没变 → 不重复识别、不新增记录；
    # 但计划表仍覆盖「还没落盘的文件」（幂等 = 同一份计划，而不是空计划）
    second = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert len(second.items) == 1
    assert second.items[0].target_name == first.items[0].target_name

    # 模拟文件被替换：改 size
    fid = fake_adapter.by_path[path.strip("/")]
    for entry in fake_adapter.children[fake_adapter.by_path[f"{SOURCE_DIR.strip('/')}/Movies"]]:
        if entry.get("fid") == fid:
            entry["size"] = 4096
    third = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert [item.origin_name for item in third.items] == ["驯龙高手.2010.1080p.mkv"]


def test_apply_moves_and_renames(db_session, fake_adapter):
    """apply 模式：真的走 mkdir / rename / move_files 三个原语。"""
    _build(
        fake_adapter,
        [
            f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv",
            f"{SOURCE_DIR}/TV/怪奇物语.S01E01.mkv",
        ],
    )
    _source, task = _make_task(db_session, mode="apply")

    run = runner.run_task(db_session, task, mode="apply", adapter=fake_adapter)
    db_session.commit()

    assert run.status == "success"
    items = {item.origin_name: item for item in run.items}
    assert items["驯龙高手.2010.1080p.mkv"].status == "applied"
    assert items["怪奇物语.S01E01.mkv"].status == "applied"

    kinds = [call[0] for call in fake_adapter.calls]
    assert "mkdir" in kinds
    assert "move_files" in kinds
    assert "rename" in kinds  # 驯龙高手 要改成 驯龙高手.2010.mkv


def test_conflict_policy_skip(db_session, fake_adapter):
    """目标目录已有同名文件 + skip 策略 → 跳过而不是覆盖。"""
    _build(fake_adapter, [f"{SOURCE_DIR}/TV/怪奇物语.S01E01.mkv"])
    # 预先在目标位置放一个同名文件
    fake_adapter.add_file(f"{TARGET_DIR}/电视剧/未分类/怪奇物语/Season 01/怪奇物语.S01E01.mkv")
    _source, task = _make_task(db_session, mode="apply")
    task.conflict_policy = "skip"

    run = runner.run_task(db_session, task, mode="apply", adapter=fake_adapter)
    db_session.commit()

    item = run.items[0]
    assert item.status == "skipped"
    assert "同名文件" in (item.reason or "") or "同名文件" in (item.error or "")


def test_applier_coexist_renames_suffix():
    assert applier.pick_coexist_name("a.mkv", set()) == "a.mkv"
    assert applier.pick_coexist_name("a.mkv", {"a.mkv"}) == "a (1).mkv"
    assert applier.pick_coexist_name("a.mkv", {"a.mkv", "a (1).mkv"}) == "a (2).mkv"


def test_scanner_extracts_dir_fid(fake_adapter):
    _build(fake_adapter, [f"{SOURCE_DIR}/TV/怪奇物语.S01E01.mkv"])
    fid = scanner.extract_dir_fid(fake_adapter, SOURCE_DIR)
    assert fid
    files, dirs_scanned, errors = scanner.walk_videos(fake_adapter, fid)
    assert errors == []
    assert dirs_scanned >= 2
    assert [item.rel_path for item in files] == ["TV/怪奇物语.S01E01.mkv"]


def test_apply_retries_once_on_move_failure(db_session, fake_adapter):
    """实测结论：刚由系统创建的目录首次移动会失败一次，重试即成功 → 必须重试。"""
    _build(fake_adapter, [f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv"])
    _source, task = _make_task(db_session, mode="apply")

    original_move = fake_adapter.move_files
    state = {"failed": 0}

    def flaky_move(fids, to_pdir_fid):
        if state["failed"] == 0:
            state["failed"] += 1
            raise RuntimeError("不支持移动系统创建文件夹")
        return original_move(fids, to_pdir_fid)

    fake_adapter.move_files = flaky_move  # type: ignore[assignment]

    run = runner.run_task(db_session, task, mode="apply", adapter=fake_adapter)
    db_session.commit()

    assert state["failed"] == 1
    item = run.items[0]
    assert item.status == "applied"
    assert item.error is None


def test_same_name_different_fid_deduped_by_fid(db_session, fake_adapter):
    """同目录同名不同 fid（夸克残留）：只落盘一项，另一项跳过并写明原因。"""
    _build(fake_adapter, [f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv"])
    # 再插一条同名文件（不同 fid，目录相同）
    fake_adapter.add_file(f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv", size=2048)
    _source, task = _make_task(db_session, mode="apply")

    run = runner.run_task(db_session, task, mode="apply", adapter=fake_adapter)
    db_session.commit()

    statuses = sorted(item.status for item in run.items)
    assert statuses == ["applied", "skipped"]
    skipped = next(item for item in run.items if item.status == "skipped")
    assert "按 fid 去重" in (skipped.reason or "")
    moves = [call for call in fake_adapter.calls if call[0] == "move_files"]
    assert len(moves) == 1
