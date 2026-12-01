"""回归测试：综艺集号（episode_seq）一次分配、永久沿用。

用户网盘的综艺文件名只有日期 + 期号（`2026.10.22_第1期_4K.mp4`、`11.26上.mp4`），
集号必须落库持久化，否则每次运行重算就会让已入库的文件名漂移：

- 同一批文件跑两次，集号与目标名必须完全一致；
- 追加一个新文件（日期更新）后，老文件的集号与目标路径不变，新文件拿「组内最大集号 + 1」。
"""

from __future__ import annotations

import json

from sqlalchemy import select

from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import episode_seq, runner

SOURCE_DIR = "/媒体库"
TARGET_DIR = "/媒体库"
VARIETY_DIR = f"{SOURCE_DIR}/电视剧/综艺/后会友期"

# 覆盖三类真实写法：纯日期 + 上/下、日期 + 期号、日期 + 版本词 + 期号 + 上/下
BASE_NAMES = [
    "2026.10.22_第1期_4K.mp4",
    "2026.10.22_沉浸版第1期_4K.mp4",
    "2026.10.22_第2期_4K.mp4",
    "2026.10.23_加更版第1期_4K.mp4",
    "2026.10.29_第3期（上）_4K.mp4",
    "2026.10.29_第3期（下）_4K.mp4",
    "11.26上.mp4",
    "11.26下.mp4",
]


def _build(adapter, paths: list[str]) -> None:
    """在假适配器里搭出目录树（父目录逐级 add_dir）。"""
    import os

    adapter.add_dir(SOURCE_DIR)
    for path in paths:
        parent = os.path.dirname(path)
        cur = ""
        for segment in parent.strip("/").split("/"):
            cur = f"{cur}/{segment}"
            adapter.add_dir(cur)
        adapter.add_file(path, size=1024)


def _make_source(db) -> MonitorSource:
    source = MonitorSource(
        name="真实网盘",
        account_name="fake",
        dir_path=SOURCE_DIR,
        recursive=True,
        poll_seconds=3600,
        enabled=False,
    )
    db.add(source)
    db.flush()
    return source


def _make_task(db, source: MonitorSource) -> MonitorOrganizeTask:
    task = MonitorOrganizeTask(
        name="综艺集号 dry-run",
        source_id=source.id,
        target_root=TARGET_DIR,
        mode="dry_run",
        conflict_policy="skip",
        action_type="move",
        media_type="auto",
        use_tmdb=False,  # 单测不联网
        ai_enabled=False,
        enabled=True,
    )
    db.add(task)
    db.flush()
    return task


def _plan_by_name(run) -> dict[str, tuple[int | None, str]]:
    """计划表按源文件名索引 → (集号, 目标文件名)。"""
    return {item.origin_name or "": (item.episode, item.target_name or "") for item in run.items}


def _seq_by_name(db) -> dict[str, int]:
    """库里的 episode_seq（持久化在 identified_json 里）按文件名索引。"""
    result: dict[str, int] = {}
    for record in db.scalars(select(MonitorFileRecord)):
        seq, _key = episode_seq.read_persisted(record.identified_json)
        if seq is not None:
            result[record.name or ""] = seq
    return result


def test_episode_seq_is_stable_across_runs(db_session, fake_adapter):
    """同一批文件跑两次，episode_seq 与目标文件名完全一致。"""
    paths = [f"{VARIETY_DIR}/{name}" for name in BASE_NAMES]
    _build(fake_adapter, paths)
    source = _make_source(db_session)
    task = _make_task(db_session, source)

    first = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert first.status == "success", first.message
    seqs_first = _seq_by_name(db_session)
    plan_first = _plan_by_name(first)

    second = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert second.status == "success", second.message

    assert _seq_by_name(db_session) == seqs_first
    assert _plan_by_name(second) == plan_first

    # 同一期的多个版本共用同一个集号；三类命名样本都要带「第N期 / 版本词 / 上·下」
    assert seqs_first["2026.10.22_第1期_4K.mp4"] == seqs_first["2026.10.22_沉浸版第1期_4K.mp4"]
    names = {item.origin_name: item.target_name for item in first.items}
    assert names["2026.10.23_加更版第1期_4K.mp4"].startswith("后会友期.S01E01.第1期.加更版")
    assert ".沉浸版" in names["2026.10.22_沉浸版第1期_4K.mp4"]
    assert names["2026.10.29_第3期（上）_4K.mp4"].startswith("后会友期.S01E03.第3期.上")


def test_new_file_appends_seq_without_shifting_old_ones(db_session, fake_adapter):
    """追加一个日期更新的新文件：老文件集号/目标不变，新文件拿最大集号 + 1。"""
    paths = [f"{VARIETY_DIR}/{name}" for name in BASE_NAMES]
    _build(fake_adapter, paths)
    source = _make_source(db_session)
    task = _make_task(db_session, source)

    first = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert first.status == "success", first.message
    seqs_before = _seq_by_name(db_session)
    plan_before = _plan_by_name(first)
    assert seqs_before, "第一批文件必须拿到集号"

    # 新一期（日期更新，期号更大）
    new_name = "2026.11.05_第4期_4K.mp4"
    fake_adapter.add_file(f"{VARIETY_DIR}/{new_name}", size=1024)

    second = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert second.status == "success", second.message
    seqs_after = _seq_by_name(db_session)
    plan_after = _plan_by_name(second)

    # 老文件的集号与目标名一个字都不能变
    for name, seq in seqs_before.items():
        assert seqs_after[name] == seq
        assert plan_after[name] == plan_before[name], name

    # 新文件 = 组内最大集号 + 1
    assert seqs_after[new_name] == max(seqs_before.values()) + 1
    stats = json.loads(second.stats_json)
    assert stats["tv"] == 1


def test_period_no_wins_over_sequence_number(db_session, fake_adapter):
    """有期号时 E 段用期号（跳期留空号），没期号才退回连续序号。"""
    names = ["2026.10.22_第1期_4K.mp4", "2026.11.05_第3期_4K.mp4", "11.26上.mp4"]
    _build(fake_adapter, [f"{VARIETY_DIR}/{name}" for name in names])
    source = _make_source(db_session)
    task = _make_task(db_session, source)

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert run.status == "success", run.message

    names_by_origin = {item.origin_name: item.target_name for item in run.items}
    # 有期号 → E 段 = 期号（只有第1、3期时允许留空 E02）
    assert names_by_origin["2026.10.22_第1期_4K.mp4"] == "后会友期.S01E01.第1期.mp4"
    assert names_by_origin["2026.11.05_第3期_4K.mp4"] == "后会友期.S01E03.第3期.mp4"
    # 没期号 → E 段 = 组内稳定连续序号（与落库的 episode_seq 一致）
    seqs = _seq_by_name(db_session)
    assert names_by_origin["11.26上.mp4"] == f"后会友期.S01E{seqs['11.26上.mp4']:02d}.上.mp4"
