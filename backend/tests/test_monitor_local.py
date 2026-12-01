"""本地目录源（source_type=local）与 LocalAdapter 的测试。

本地模式下「fid 就是绝对路径」：所有原语直接落到文件系统上，
所以这里用 `tmp_path` 造目录树，绝不碰仓库里的 data/。
"""

from __future__ import annotations

import json
import os

from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import runner, scanner
from app.services.monitor_organize.local_adapter import LocalAdapter


def _tree(root):
    """造一棵小目录树：待整理/{Movies/驯龙高手.2010.1080p.mkv, TV/怪奇物语.S01E01.mkv}。"""
    movies = root / "Movies"
    tv = root / "TV"
    movies.mkdir(parents=True)
    tv.mkdir(parents=True)
    (movies / "驯龙高手.2010.1080p.mkv").write_bytes(b"x" * 1024)
    (tv / "怪奇物语.S01E01.mkv").write_bytes(b"x" * 2048)
    return root


# ---------------------------------------------------------------- LocalAdapter 原语


def test_local_adapter_ls_dir(tmp_path):
    root = _tree(tmp_path / "待整理")
    adapter = LocalAdapter(str(root))

    listing = adapter.ls_dir(str(root))
    assert listing["code"] == 0
    entries = listing["data"]["list"]
    assert {entry["file_name"] for entry in entries} == {"Movies", "TV"}
    # fid 就是绝对路径，dir 是父目录，目录项带 is_dir
    assert {entry["fid"] for entry in entries} == {str(root / "Movies"), str(root / "TV")}
    # base_adapter 的条目里 "dir" 是「是否目录」的布尔标记（drama_executor._is_dir 就是这么读的）
    assert all(entry["dir"] is True for entry in entries)
    assert all(entry["size"] == 0 for entry in entries)  # 目录不带体积

    movie_listing = adapter.ls_dir(str(root / "Movies"))
    movie_entry = movie_listing["data"]["list"][0]
    assert movie_entry["file_name"] == "驯龙高手.2010.1080p.mkv"
    assert movie_entry["size"] == 1024
    assert movie_entry["dir"] is False
    assert movie_entry["updated_at"]  # 有 mtime 文本

    # 不存在的目录：不抛异常，返回 code=-1（与网盘适配器一致的「软失败」）
    missing = adapter.ls_dir(str(tmp_path / "不存在"))
    assert missing["code"] == -1
    assert missing.get("message")


def test_local_adapter_mkdir_and_get_fids(tmp_path):
    adapter = LocalAdapter(str(tmp_path))
    target = tmp_path / "已整理" / "电影"

    assert adapter.mkdir(str(target))["code"] == 0
    assert target.is_dir()
    # 幂等：已存在再 mkdir 也返回 0
    assert adapter.mkdir(str(target))["code"] == 0

    got = adapter.get_fids([str(target), str(tmp_path / "缺的目录")])
    assert [item["fid"] for item in got] == [str(target)]
    # file_path 原样回传（调用方靠它做映射）
    assert got[0]["file_path"] == str(target)


def test_local_adapter_rename(tmp_path):
    root = _tree(tmp_path / "待整理")
    adapter = LocalAdapter(str(root))
    fid = str(root / "Movies" / "驯龙高手.2010.1080p.mkv")

    response = adapter.rename(fid, "驯龙高手.2010.mkv")
    assert response["code"] == 0
    assert not os.path.exists(fid)
    assert (root / "Movies" / "驯龙高手.2010.mkv").exists()
    # 返回新路径作为 fid（本地模式下 fid 会随改名变化）
    assert response["data"]["fid"] == str(root / "Movies" / "驯龙高手.2010.mkv")

    # 不允许把名字改成带路径的（避免越界）
    assert adapter.rename(str(root / "Movies" / "驯龙高手.2010.mkv"), "../跑出去.mkv")["code"] == -1


def test_local_adapter_move_files(tmp_path):
    root = _tree(tmp_path / "待整理")
    adapter = LocalAdapter(str(root))
    fid = str(root / "Movies" / "驯龙高手.2010.1080p.mkv")
    target_dir = tmp_path / "已整理" / "电影" / "驯龙高手 (2010)"
    target_dir.mkdir(parents=True)

    response = adapter.move_files([fid], str(target_dir))
    assert response["code"] == 0
    assert not os.path.exists(fid)
    assert (target_dir / "驯龙高手.2010.1080p.mkv").exists()

    # 目标目录不存在：失败但不抛异常
    bad = adapter.move_files([fid], str(tmp_path / "没有这个目录"))
    assert bad["code"] == -1


def test_local_adapter_delete(tmp_path):
    root = _tree(tmp_path / "待整理")
    adapter = LocalAdapter(str(root))
    file_path = str(root / "TV" / "怪奇物语.S01E01.mkv")

    assert adapter.delete([file_path])["code"] == 0
    assert not os.path.exists(file_path)

    empty_dir = root / "空的"
    empty_dir.mkdir()
    assert adapter.delete([str(empty_dir)])["code"] == 0
    assert not empty_dir.exists()

    # 非空目录不删（os.rmdir 语义），且返回失败
    assert adapter.delete([str(root / "Movies")])["code"] == -1
    assert (root / "Movies").exists()


# 与「本地源适配器」相关：扫描侧复用同一套 video_exts / exclude_keywords / recursive


def test_local_walk_respects_exts_and_recursive(tmp_path):
    root = tmp_path / "待整理"
    (root / "Movies").mkdir(parents=True)
    (root / "Movies" / "a.mkv").write_bytes(b"x")
    (root / "Movies" / "b.txt").write_bytes(b"x")
    (root / "Movies" / "sample" / "c.mp4").parent.mkdir(parents=True)
    (root / "Movies" / "sample" / "c.mp4").write_bytes(b"x")
    (root / "散在根目录.mkv").write_bytes(b"x")

    files, dirs_scanned, errors = scanner.walk_local_videos(root)
    assert errors == []
    assert sorted(item.rel_path for item in files) == ["Movies/a.mkv", "Movies/sample/c.mp4", "散在根目录.mkv"]
    assert all(item.fid.startswith(str(root)) for item in files)
    assert dirs_scanned == 3  # 根 / Movies / Movies/sample

    # recursive=False 只看监控根本层（不进子目录）
    flat_files, flat_dirs, _errors = scanner.walk_local_videos(root, recursive=False)
    assert [item.rel_path for item in flat_files] == ["散在根目录.mkv"]
    assert flat_dirs == 1


def test_local_scan_source_missing_dir_reports_error(db_session, tmp_path):
    source = MonitorSource(
        source_type="local",
        name="本地待整理",
        account_name="",
        dir_path=str(tmp_path / "不存在的目录"),
        recursive=True,
    )
    db_session.add(source)
    db_session.flush()

    outcome = scanner.scan_source(db_session, source, LocalAdapter(str(tmp_path)), root_fid=str(source.dir_path))
    assert outcome.scanned_files == 0
    assert any("本地监控目录不存在" in error for error in outcome.errors)


# ---------------------------------------------------------------- 本地源端到端


def _tree_works(root):
    """端到端用目录树：每个作品一个目录（作品名取自父目录，命名稳定，不依赖临时目录名）。"""
    (root / "驯龙高手 (2010)").mkdir(parents=True)
    (root / "怪奇物语").mkdir(parents=True)
    (root / "驯龙高手 (2010)" / "驯龙高手.2010.1080p.mkv").write_bytes(b"x" * 1024)
    (root / "怪奇物语" / "怪奇物语.S01E01.mkv").write_bytes(b"x" * 2048)
    return root


def _make_local_task(db, *, source_dir: str, target_root: str, **overrides) -> MonitorOrganizeTask:
    source = MonitorSource(
        source_type="local",
        name="本地待整理",
        account_name="",
        dir_path=source_dir,
        recursive=True,
        poll_seconds=600,
        enabled=True,
    )
    db.add(source)
    db.flush()
    kwargs = dict(
        name="本地整理任务",
        source_id=source.id,
        target_root=target_root,
        conflict_policy="skip",
        use_tmdb=False,
        ai_enabled=False,
    )
    kwargs.update(overrides)
    task = MonitorOrganizeTask(**kwargs)
    db.add(task)
    db.flush()
    return task


def test_local_source_dry_run_plan(db_session, tmp_path):
    # 监控根用「媒体/待整理」这种结构目录 + 每个作品一个子目录（作品名稳定）
    source_dir = _tree_works(tmp_path / "媒体" / "待整理")
    task = _make_local_task(
        db_session,
        source_dir=str(source_dir),
        target_root=str(tmp_path / "已整理"),
    )

    # adapter 传 None：本地源由 runner.get_source_adapter 自动装配 LocalAdapter
    run = runner.run_task(db_session, task, mode="dry_run", adapter=None)
    db_session.commit()

    assert run.status == "success"
    items = {item.origin_name: item for item in run.items}
    assert items["驯龙高手.2010.1080p.mkv"].target_dir == "电影/外语电影/驯龙高手 (2010)"
    assert items["怪奇物语.S01E01.mkv"].target_dir == "电视剧/未分类/怪奇物语/Season 01"
    # dry-run 不能动文件系统
    assert (source_dir / "驯龙高手 (2010)" / "驯龙高手.2010.1080p.mkv").exists()
    assert not (tmp_path / "已整理").exists()


def test_local_source_apply_moves_files(db_session, tmp_path):
    source_dir = _tree_works(tmp_path / "媒体" / "待整理")
    target_root = tmp_path / "已整理"
    task = _make_local_task(db_session, source_dir=str(source_dir), target_root=str(target_root))

    run = runner.run_task(db_session, task, mode="apply", adapter=None)
    db_session.commit()

    assert run.status == "success"
    assert all(item.status == "applied" for item in run.items)
    assert (target_root / "电影" / "外语电影" / "驯龙高手 (2010)" / "驯龙高手.2010.mkv").exists()
    assert (target_root / "电视剧" / "未分类" / "怪奇物语" / "Season 01" / "怪奇物语.S01E01.mkv").exists()
    # 源文件已经被搬走
    assert not (source_dir / "驯龙高手 (2010)" / "驯龙高手.2010.1080p.mkv").exists()


def test_local_source_apply_cleans_empty_dirs(db_session, tmp_path):
    source_dir = _tree_works(tmp_path / "媒体" / "待整理")
    task = _make_local_task(
        db_session,
        source_dir=str(source_dir),
        target_root=str(tmp_path / "已整理"),
        clean_empty_dirs=True,
    )

    run = runner.run_task(db_session, task, mode="apply", adapter=None)
    db_session.commit()

    assert run.status == "success"
    # 两个作品目录被搬空 → 逐个删掉；监控根目录保留
    assert json.loads(run.stats_json)["cleaned_dirs"] == 2
    assert source_dir.is_dir()
    assert not (source_dir / "驯龙高手 (2010)").exists()
    assert not (source_dir / "怪奇物语").exists()


def test_local_source_apply_keeps_dir_with_other_files(db_session, tmp_path):
    """目录里还有别的文件 → 不清空目录（不误删用户的东西）。"""
    source_dir = _tree_works(tmp_path / "媒体" / "待整理")
    (source_dir / "驯龙高手 (2010)" / "说明.txt").write_bytes(b"x")
    task = _make_local_task(
        db_session,
        source_dir=str(source_dir),
        target_root=str(tmp_path / "已整理"),
        clean_empty_dirs=True,
    )

    run = runner.run_task(db_session, task, mode="apply", adapter=None)
    db_session.commit()

    assert json.loads(run.stats_json)["cleaned_dirs"] == 1  # 只清掉被搬空的 怪奇物语
    assert (source_dir / "驯龙高手 (2010)" / "说明.txt").exists()
    assert not (source_dir / "怪奇物语").exists()


# ---------------------------------------------------------------- 本地模式的冲突策略


def test_local_apply_conflict_policy_coexist(tmp_path, db_session):
    """coexist：目标已有同名文件时改成 `xxx (1).mkv`，两份都留着。"""
    source_dir = _tree_works(tmp_path / "媒体" / "待整理")
    target_root = tmp_path / "已整理"
    occupied = target_root / "电影" / "外语电影" / "驯龙高手 (2010)"
    occupied.mkdir(parents=True)
    (occupied / "驯龙高手.2010.mkv").write_bytes(b"old")
    task = _make_local_task(
        db_session,
        source_dir=str(source_dir),
        target_root=str(target_root),
        conflict_policy="coexist",
    )

    run = runner.run_task(db_session, task, mode="apply", adapter=None)
    db_session.commit()

    assert run.status == "success"
    names = sorted(p.name for p in occupied.iterdir())
    assert names == ["驯龙高手.2010 (1).mkv", "驯龙高手.2010.mkv"]
    assert (occupied / "驯龙高手.2010.mkv").read_bytes() == b"old"  # 原文件没被动


def test_local_apply_conflict_policy_skip(tmp_path, db_session):
    """skip（默认）：目标已有同名文件 → 计划项 skipped，源文件原地不动。"""
    source_dir = _tree_works(tmp_path / "媒体" / "待整理")
    target_root = tmp_path / "已整理"
    occupied = target_root / "电影" / "外语电影" / "驯龙高手 (2010)"
    occupied.mkdir(parents=True)
    (occupied / "驯龙高手.2010.mkv").write_bytes(b"old")
    task = _make_local_task(
        db_session,
        source_dir=str(source_dir),
        target_root=str(target_root),
        conflict_policy="skip",
    )

    run = runner.run_task(db_session, task, mode="apply", adapter=None)
    db_session.commit()

    items = {item.origin_name: item for item in run.items}
    assert items["驯龙高手.2010.1080p.mkv"].status == "skipped"
    assert (occupied / "驯龙高手.2010.mkv").read_bytes() == b"old"
    assert (source_dir / "驯龙高手 (2010)" / "驯龙高手.2010.1080p.mkv").exists()


def test_local_rename_mode_keeps_directory(tmp_path, db_session):
    """action_type=rename：原地改名，不新建目录、不动目录结构、不用 target_root。"""
    source_dir = _tree_works(tmp_path / "媒体" / "待整理")
    task = _make_local_task(
        db_session,
        source_dir=str(source_dir),
        target_root=str(tmp_path / "不该用到"),
        action_type="rename",
    )

    run = runner.run_task(db_session, task, mode="apply", adapter=None)
    db_session.commit()

    assert run.status == "success"
    assert all(item.action == "rename" for item in run.items)
    # 就在原目录里改名
    assert (source_dir / "驯龙高手 (2010)" / "驯龙高手.2010.mkv").exists()
    assert not (source_dir / "驯龙高手 (2010)" / "驯龙高手.2010.1080p.mkv").exists()
    # 目标根没被创建，分类目录也没出现
    assert not (tmp_path / "不该用到").exists()
