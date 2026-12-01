"""回归测试：监控整理两处实测严重缺陷修复。

1. 显式集号/8位日期期号不得被组内连续序号覆盖：
   - `怪奇物语.S04E05.2160p.UHD.BluRay.x265.mkv` → `怪奇物语.S04E05.mkv`（严禁落成 `S04E01`）
   - `第20240815期` / `第20240822期` → 保留 `E20240815` / `E20240822`（严禁丢失期号变成 `E01`/`E02`）
2. 散落文件优先取文件名去噪标题，严禁被 scan_root 目录名（如 `in` 或自定义暂存目录名）劫持：
   - `/app/backend/data/_selftest/in/电影/沙丘2.Dune.Part.Two.2024.2160p.mkv` → `沙丘2 (2024)/沙丘2.2024.mkv`
"""

from __future__ import annotations

import os

from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import runner


def _build(adapter, root: str, paths: list[str]) -> None:
    adapter.add_dir(root)
    for path in paths:
        parent = os.path.dirname(path)
        cur = ""
        for seg in parent.strip("/").split("/"):
            cur = f"{cur}/{seg}"
            adapter.add_dir(cur)
        adapter.add_file(path, size=2048)


def _run_plan(db_session, adapter, *, scan_root: str, target_root: str, paths: list[str]):
    _build(adapter, scan_root, paths)
    source = MonitorSource(
        name="自测暂存源",
        account_name="fake",
        dir_path=scan_root,
        recursive=True,
        poll_seconds=3600,
        enabled=False,
    )
    db_session.add(source)
    db_session.flush()
    task = MonitorOrganizeTask(
        name="自测整理任务",
        source_id=source.id,
        target_root=target_root,
        mode="dry_run",
        conflict_policy="skip",
        action_type="move",
        media_type="auto",
        use_tmdb=False,
        ai_enabled=False,
        enabled=True,
    )
    db_session.add(task)
    db_session.flush()
    run = runner.run_task(db_session, task, mode="dry_run", adapter=adapter)
    db_session.commit()
    return run


def test_explicit_episode_and_date_period_never_overwritten_by_seq(db_session, fake_adapter):
    scan_root = "/app/backend/data/_selftest/in"
    paths = [
        f"{scan_root}/电视剧/怪奇物语.S04E05.2160p.UHD.BluRay.x265.mkv",
        f"{scan_root}/电视剧/怪奇物语.S04E06.2160p.UHD.BluRay.x265.mkv",
        f"{scan_root}/电视剧/The.Boys.S03.COMPLETE.2160p.mkv",
        f"{scan_root}/综艺/披荆斩棘/披荆斩棘.第20240815期.4K.mp4",
        f"{scan_root}/综艺/披荆斩棘/披荆斩棘.第20240822期.4K.mp4",
    ]
    run = _run_plan(db_session, fake_adapter, scan_root=scan_root, target_root="/媒体库", paths=paths)
    assert run.status == "success", run.message

    by_name = {it.origin_name: it for it in run.items}

    st5 = by_name["怪奇物语.S04E05.2160p.UHD.BluRay.x265.mkv"]
    st6 = by_name["怪奇物语.S04E06.2160p.UHD.BluRay.x265.mkv"]
    assert (st5.title, st5.season, st5.episode, st5.target_name) == ("怪奇物语", 4, 5, "怪奇物语.S04E05.mkv")
    assert (st6.title, st6.season, st6.episode, st6.target_name) == ("怪奇物语", 4, 6, "怪奇物语.S04E06.mkv")

    pack = by_name["The.Boys.S03.COMPLETE.2160p.mkv"]
    assert pack.season == 3
    assert pack.episode is None
    assert pack.status == "needs_confirm"

    v1 = by_name["披荆斩棘.第20240815期.4K.mp4"]
    v2 = by_name["披荆斩棘.第20240822期.4K.mp4"]
    assert v1.episode == 20240815
    assert v2.episode == 20240822
    assert "E20240815" in (v1.target_name or "") and "第20240815期" in (v1.target_name or "")
    assert "E20240822" in (v2.target_name or "") and "第20240822期" in (v2.target_name or "")


def test_no_episode_files_assign_stable_seq_without_reshuffling(db_session, fake_adapter):
    scan_root = "/app/backend/data/_selftest/in_seq"
    paths = [
        f"{scan_root}/综艺/花絮合集/精彩片段_A.mp4",
        f"{scan_root}/综艺/花絮合集/精彩片段_B.mp4",
        f"{scan_root}/综艺/花絮合集/精彩片段_C.mp4",
    ]
    _build(fake_adapter, scan_root, paths)
    source = MonitorSource(
        name="无集号稳定序号源",
        account_name="fake",
        dir_path=scan_root,
        recursive=True,
        poll_seconds=3600,
        enabled=False,
    )
    db_session.add(source)
    db_session.flush()
    task = MonitorOrganizeTask(
        name="无集号稳定序号任务",
        source_id=source.id,
        target_root="/媒体库",
        mode="dry_run",
        conflict_policy="skip",
        action_type="move",
        media_type="tv",
        use_tmdb=False,
        ai_enabled=False,
        enabled=True,
    )
    db_session.add(task)
    db_session.flush()

    run1 = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    map1 = {it.origin_name: it.episode for it in run1.items}
    assert sorted(map1.values()) == [1, 2, 3]

    # 再跑一次不重排（且新增文件不会打乱已有序号）
    run2 = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    map2 = {it.origin_name: it.episode for it in run2.items}
    assert map2 == map1


def test_loose_files_use_filename_title_not_scan_root_name(db_session, fake_adapter):
    # 场景 A：scan_root 名为 in（且父目录含 _selftest/data）
    scan_root_a = "/app/backend/data/_selftest/in"
    run_a = _run_plan(
        db_session,
        fake_adapter,
        scan_root=scan_root_a,
        target_root="/媒体库",
        paths=[
            f"{scan_root_a}/电影/沙丘2.Dune.Part.Two.2024.2160p.WEB-DL.mkv",
            f"{scan_root_a}/电影/奥本海默.Oppenheimer.2023.1080p.mkv",
        ],
    )
    assert run_a.status == "success", run_a.message
    items_a = {it.origin_name: it for it in run_a.items}

    dune = items_a["沙丘2.Dune.Part.Two.2024.2160p.WEB-DL.mkv"]
    assert dune.title == "沙丘2"
    assert dune.year == 2024
    assert dune.target_dir == "电影/外语电影/沙丘2 (2024)"
    assert dune.target_name == "沙丘2.2024.mkv"

    opp = items_a["奥本海默.Oppenheimer.2023.1080p.mkv"]
    assert opp.title == "奥本海默"
    assert opp.target_name == "奥本海默.2023.mkv"

    # 场景 B：即使 scan_root 是一个任意自定义名称（不在内置跳过词表里），散落文件依然优先取文件名标题
    scan_root_b = "/custom_dropzone"
    run_b = _run_plan(
        db_session,
        fake_adapter,
        scan_root=scan_root_b,
        target_root="/媒体库",
        paths=[f"{scan_root_b}/电影/沙丘2.Dune.Part.Two.2024.2160p.mkv"],
    )
    assert run_b.status == "success", run_b.message
    dune_b = run_b.items[0]
    assert dune_b.title == "沙丘2"
    assert dune_b.target_name == "沙丘2.2024.mkv"
