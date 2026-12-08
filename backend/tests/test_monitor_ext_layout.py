"""监控整理扩展功能的测试：原地重命名 / 4 种目录布局 / 洗版择优 / 清理空源目录。

用 `conftest.FakeAdapter`（只记录原语调用）验证计划表，
再用本文件里的 `MovingFakeAdapter`（真的维护目录树）验证 apply 之后的副作用。
"""

from __future__ import annotations

import json

from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import runner
from conftest import FakeAdapter  # pytest 的 rootdir 会把 tests/ 放进 sys.path

SOURCE_DIR = "/媒体/待整理"
TARGET_DIR = "/媒体/已整理"

MOVIE = f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv"
TV = f"{SOURCE_DIR}/TV/怪奇物语.S01E01.mkv"


class MovingFakeAdapter(FakeAdapter):
    """在 FakeAdapter 之上真正维护目录树：rename / move_files / delete 都改 children。

    conftest 的 FakeAdapter 只记录调用（现有测试依赖这个语义），
    这里单独子类化，避免改动共享夹具。
    """

    def _remove_entry(self, parent_fid: str, fid: str) -> dict | None:
        entries = self.children.get(str(parent_fid), [])
        for entry in entries:
            if str(entry.get("fid")) == str(fid):
                entries.remove(entry)
                return entry
        return None

    def _parent_of(self, fid: str) -> str | None:
        for parent_fid, entries in self.children.items():
            for entry in entries:
                if str(entry.get("fid")) == str(fid):
                    return str(parent_fid)
        return None

    def rename(self, fid, file_name):
        self.calls.append(("rename", str(fid), file_name))
        parent_fid = self._parent_of(fid)
        if parent_fid is None:
            return {"code": -1, "message": "文件不存在"}
        entry = self._remove_entry(parent_fid, fid)
        entry["file_name"] = file_name
        self.children[parent_fid].append(entry)
        # 路径索引同步：把旧路径换成新路径
        for path, mapped in list(self.by_path.items()):
            if mapped == str(fid):
                parent_path = path.rsplit("/", 1)[0] if "/" in path else ""
                self.by_path.pop(path, None)
                new_path = f"{parent_path}/{file_name}".strip("/")
                self.by_path[new_path] = str(fid)
                break
        return {"code": 0, "data": {"fid": str(fid)}}

    def move_files(self, fids, to_pdir_fid):
        self.calls.append(("move_files", tuple(str(f) for f in fids), str(to_pdir_fid)))
        for fid in fids:
            parent_fid = self._parent_of(fid)
            if parent_fid is None:
                return {"code": -1, "message": "文件不存在"}
            entry = self._remove_entry(parent_fid, str(fid))
            self.children.setdefault(str(to_pdir_fid), []).append(entry)
            # 路径索引同步：换成目标目录路径 + 原文件名
            target_path = next((path for path, mapped in self.by_path.items() if mapped == str(to_pdir_fid)), "")
            name = str(entry.get("file_name") or "")
            for path, mapped in list(self.by_path.items()):
                if mapped == str(fid):
                    self.by_path.pop(path, None)
                    break
            self.by_path[f"{target_path}/{name}".strip("/")] = str(fid)
        return {"code": 0, "message": "ok"}

    def delete(self, filelist):
        self.calls.append(("delete", tuple(str(f) for f in filelist)))
        for fid in filelist:
            parent_fid = self._parent_of(fid)
            if parent_fid is not None:
                self._remove_entry(parent_fid, str(fid))
            self.children.pop(str(fid), None)
            for path, mapped in list(self.by_path.items()):
                if mapped == str(fid):
                    self.by_path.pop(path, None)
                    break
        return {"code": 0}


def _make_task(db, *, overrides: dict | None = None, target_root: str = TARGET_DIR):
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
    kwargs = dict(
        name="测试整理任务",
        source_id=source.id,
        target_root=target_root,
        conflict_policy="skip",
        use_tmdb=False,  # 单测不联网
        ai_enabled=False,
    )
    kwargs.update(overrides or {})
    task = MonitorOrganizeTask(**kwargs)
    db.add(task)
    db.flush()
    return source, task


# ---------------------------------------------------------------- 1) rename 原地改名


def test_rename_keeps_target_dir_as_source_dir(db_session, fake_adapter):
    """action_type=rename：目标目录 = 源文件所在目录，不改目录结构、不套分类规则。"""
    fake_adapter.add_file(MOVIE)
    fake_adapter.add_file(TV)
    _source, task = _make_task(db_session, overrides={"action_type": "rename"})

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    items = {item.origin_name: item for item in run.items}
    movie = items["驯龙高手.2010.1080p.mkv"]
    tv = items["怪奇物语.S01E01.mkv"]

    # 目录仍是源相对目录（Movies / TV），而不是 target_root 下的分类目录
    assert movie.target_dir == "Movies"
    assert tv.target_dir == "TV"
    # 文件名照旧按命名模板改
    assert movie.target_name == "驯龙高手.2010.mkv"
    assert tv.target_name == "怪奇物语.S01E01.mkv"
    # 计划表里的 dest_path 用源目录为基准
    assert movie.action == "rename"
    assert tv.action == "rename"
    assert fake_adapter.calls == []  # dry-run 只出计划


def test_rename_apply_calls_rename_without_move(db_session):
    """apply：rename 模式只发 rename（不发 move，也不 mkdir 分类目录）。"""
    adapter = MovingFakeAdapter()
    adapter.add_file(MOVIE)
    _source, task = _make_task(db_session, overrides={"action_type": "rename"})

    run = runner.run_task(db_session, task, mode="apply", adapter=adapter)
    db_session.commit()

    item = run.items[0]
    assert item.status == "applied"
    kinds = [call[0] for call in adapter.calls]
    assert "rename" in kinds
    assert "move_files" not in kinds
    # 文件仍在 Movies 下，只是改了名
    assert f"{SOURCE_DIR}/Movies/驯龙高手.2010.mkv".strip("/") in adapter.by_path
    assert f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv".strip("/") not in adapter.by_path


# ---------------------------------------------------------------- 2) 4 种目录布局


def test_dir_layout_auto(db_session, fake_adapter):
    fake_adapter.add_file(MOVIE)
    fake_adapter.add_file(TV)
    _source, task = _make_task(db_session, overrides={"dir_layout": "auto"})

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    items = {item.origin_name: item for item in run.items}
    assert items["驯龙高手.2010.1080p.mkv"].target_dir == "电影/外语电影/驯龙高手 (2010)"
    assert items["怪奇物语.S01E01.mkv"].target_dir == "电视剧/未分类/怪奇物语/Season 01"


def test_dir_layout_flat(db_session, fake_adapter):
    """flat：作品目录直接放 target_root 下，忽略分类规则。"""
    fake_adapter.add_file(MOVIE)
    fake_adapter.add_file(TV)
    _source, task = _make_task(db_session, overrides={"dir_layout": "flat"})

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    items = {item.origin_name: item for item in run.items}
    assert items["驯龙高手.2010.1080p.mkv"].target_dir == "驯龙高手 (2010)"
    assert items["怪奇物语.S01E01.mkv"].target_dir == "怪奇物语/Season 01"


def test_dir_layout_source(db_session, fake_adapter):
    """source：完全沿用源相对目录，只重命名文件。"""
    fake_adapter.add_file(MOVIE)
    fake_adapter.add_file(TV)
    _source, task = _make_task(db_session, overrides={"dir_layout": "source"})

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    items = {item.origin_name: item for item in run.items}
    assert items["驯龙高手.2010.1080p.mkv"].target_dir == "Movies"
    assert items["怪奇物语.S01E01.mkv"].target_dir == "TV"
    # 文件名仍然按模板改（否则「整理」就没意义了）
    assert items["驯龙高手.2010.1080p.mkv"].target_name == "驯龙高手.2010.mkv"


def test_dir_layout_keep_category(db_session, fake_adapter):
    """keep_category：保留源相对路径第一层目录名，其后接作品目录(/季)。"""
    fake_adapter.add_file(MOVIE)
    fake_adapter.add_file(TV)
    _source, task = _make_task(db_session, overrides={"dir_layout": "keep_category"})

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    items = {item.origin_name: item for item in run.items}
    assert items["驯龙高手.2010.1080p.mkv"].target_dir == "Movies/驯龙高手 (2010)"
    assert items["怪奇物语.S01E01.mkv"].target_dir == "TV/怪奇物语/Season 01"


def test_dir_layout_unknown_value_falls_back_to_auto():
    """非法布局值回落 auto（不抛异常，配置写错也不至于整次运行失败）。"""
    from app.services.monitor_organize import naming

    assert naming.normalize_dir_layout("wildcard") == "auto"
    assert naming.normalize_dir_layout(None) == "auto"
    assert naming.normalize_dir_layout("FLAT") == "flat"


# ---------------------------------------------------------------- 3) 洗版择优


def test_dedupe_keep_best_keeps_highest_resolution(db_session, fake_adapter):
    """同作品同季同集：保留 2160p，1080p 标 skipped 且原因写明保留谁。"""
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.1080p.mkv", size=1024)
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.2160p.mkv", size=900)
    _source, task = _make_task(db_session, overrides={"dedupe_policy": "keep_best"})

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    items = {item.origin_name: item for item in run.items}
    winner = items["怪奇物语.S01E01.2160p.mkv"]
    loser = items["怪奇物语.S01E01.1080p.mkv"]

    assert winner.status == "planned"
    assert loser.status == "skipped"
    assert loser.action == "none"
    assert "洗版淘汰" in (loser.reason or "")
    assert "怪奇物语.S01E01.2160p.mkv" in (loser.reason or "")
    assert "2160p" in (loser.reason or "")
    assert json.loads(run.stats_json)["deduped"] == 1


def test_dedupe_policy_off_does_not_drop_versions(db_session, fake_adapter):
    """dedupe_policy=off（默认）：不做洗版择优，stats.deduped 恒为 0。"""
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.1080p.mkv", size=1024)
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.2160p.mkv", size=900)
    _source, task = _make_task(db_session)

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    assert json.loads(run.stats_json)["deduped"] == 0
    assert all("洗版淘汰" not in (item.reason or "") for item in run.items)


def test_dedupe_keep_best_does_not_drop_other_parts_or_years(db_session, fake_adapter):
    """同作品同集但「内容不同」的不能互相淘汰：上/下期、同名不同年。"""
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/后会友期.2026.10.22_第1期（上）_4K.mp4", size=4096)
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/后会友期.2026.10.22_第1期（下）_4K.mp4", size=4096)
    fake_adapter.add_file(f"{SOURCE_DIR}/Movies/驯龙高手.2010.1080p.mkv", size=2048)
    fake_adapter.add_file(f"{SOURCE_DIR}/Movies/驯龙高手.2017.1080p.mkv", size=2048)
    _source, task = _make_task(db_session, overrides={"dedupe_policy": "keep_best"})

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    # 目标文件名不同 → 不在同一个择优桶里，全部保留
    assert json.loads(run.stats_json)["deduped"] == 0
    assert all("洗版淘汰" not in (item.reason or "") for item in run.items)
    assert len({item.target_name for item in run.items if item.target_name}) == 4


def test_dedupe_keep_best_apply_moves_only_winner(db_session):
    """apply 场景：淘汰项不进执行，只搬优胜版本。"""
    adapter = MovingFakeAdapter()
    adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.1080p.mkv", size=1024)
    adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.2160p.mkv", size=900)
    _source, task = _make_task(db_session, overrides={"dedupe_policy": "keep_best"})

    run = runner.run_task(db_session, task, mode="apply", adapter=adapter)
    db_session.commit()

    statuses = {item.origin_name: item.status for item in run.items}
    assert statuses["怪奇物语.S01E01.2160p.mkv"] == "applied"
    assert statuses["怪奇物语.S01E01.1080p.mkv"] == "skipped"
    moves = [call for call in adapter.calls if call[0] == "move_files"]
    assert len(moves) == 1


# ---------------------------------------------------------------- 4) 清理空源目录


def test_clean_empty_dirs_removes_vacated_source_dirs(db_session):
    adapter = MovingFakeAdapter()
    adapter.add_file(MOVIE)
    _source, task = _make_task(db_session, overrides={"clean_empty_dirs": True})

    run = runner.run_task(db_session, task, mode="apply", adapter=adapter)
    db_session.commit()

    assert run.status == "success"
    # Movies / TV 两个源目录都被搬空 → 清理；监控根目录本身永不删除
    assert json.loads(run.stats_json)["cleaned_dirs"] == 1
    deleted = [call for call in adapter.calls if call[0] == "delete"]
    assert len(deleted) == 1  # 只删了被搬空的 Movies，没往上删根目录
    assert f"{SOURCE_DIR}/Movies".strip("/") not in adapter.by_path
    assert SOURCE_DIR.strip("/") in adapter.by_path


def test_clean_empty_dirs_stops_at_non_empty_dir(db_session):
    """源目录里还有别的文件（非视频）→ 不清，且不会继续往上清。"""
    adapter = MovingFakeAdapter()
    adapter.add_file(MOVIE)
    adapter.add_file(f"{SOURCE_DIR}/Movies/说明.txt", size=10)  # 不是视频，扫描不到但占着目录
    _source, task = _make_task(db_session, overrides={"clean_empty_dirs": True})

    run = runner.run_task(db_session, task, mode="apply", adapter=adapter)
    db_session.commit()

    assert run.items[0].status == "applied"
    assert json.loads(run.stats_json)["cleaned_dirs"] == 0
    assert not [call for call in adapter.calls if call[0] == "delete"]
    assert f"{SOURCE_DIR}/Movies/说明.txt".strip("/") in adapter.by_path


def test_clean_empty_dirs_disabled_by_default(db_session):
    adapter = MovingFakeAdapter()
    adapter.add_file(MOVIE)
    _source, task = _make_task(db_session)

    run = runner.run_task(db_session, task, mode="apply", adapter=adapter)
    db_session.commit()

    assert json.loads(run.stats_json)["cleaned_dirs"] == 0
    assert not [call for call in adapter.calls if call[0] == "delete"]


# ---------------------------------------------------------------- 端到端 dry-run 日志


def test_end_to_end_dry_run_log_snippet(db_session, fake_adapter):
    """端到端 dry-run：rename + keep_best + 清理开关，把日志片段固化下来。"""
    fake_adapter.add_file(MOVIE)
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.1080p.mkv", size=1024)
    fake_adapter.add_file(f"{SOURCE_DIR}/TV/怪奇物语.S01E01.2160p.mkv", size=900)
    _source, task = _make_task(
        db_session,
        overrides={
            "action_type": "rename",
            "dedupe_policy": "keep_best",
            "clean_empty_dirs": True,
        },
    )

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    log = run.log_text or ""
    assert "整理方式：原地改名（不改目录结构）｜目录布局：auto" in log
    assert "洗版择优：淘汰 1 个低优先级版本" in log
    assert "[dry-run] 只生成计划表，未对网盘做任何写操作" in log
    assert fake_adapter.calls == []
    assert run.status == "success"


# ---------------------------------------------------------------- 与后处理模块的接口


def test_post_actions_hook_receives_items_and_logs(db_session, fake_adapter, monkeypatch):
    """apply 成功后按约定调用 run_post_actions；返回值写进日志。"""
    fake_adapter.add_file(MOVIE)
    _source, task = _make_task(db_session, target_root=TARGET_DIR)
    seen: list[dict] = []

    def fake_hook(db, *, task, run, items, log):
        seen.append({"task_id": task.id, "run_id": run.id, "items": len(items)})
        log.append("后处理：测试桩摘要")
        return {"strm": 1}

    monkeypatch.setattr(runner, "run_post_actions", fake_hook)

    run = runner.run_task(db_session, task, mode="apply", adapter=fake_adapter)
    db_session.commit()

    assert seen and seen[0]["items"] == len(run.items)
    assert "后处理：测试桩摘要" in (run.log_text or "")


def test_post_actions_failure_does_not_break_run(db_session, fake_adapter, monkeypatch):
    """后处理炸了只记日志，run 仍然是 success（整理结果不能被子系统拖垮）。"""
    fake_adapter.add_file(MOVIE)
    _source, task = _make_task(db_session)

    def boom(db, *, task, run, items, log):
        raise RuntimeError("STRM 生成失败")

    monkeypatch.setattr(runner, "run_post_actions", boom)

    run = runner.run_task(db_session, task, mode="apply", adapter=fake_adapter)
    db_session.commit()

    assert run.status in ("success", "partial")
    assert "后处理失败：STRM 生成失败" in (run.log_text or "")
    assert run.items[0].status == "applied"


def test_post_actions_round_trip_helpers():
    """post_actions_json（列）↔ post_actions（schema）的编解码。"""
    from app.api.routes.monitor_organize import _decode_post_actions, _encode_post_actions

    assert _encode_post_actions(None) is None
    assert _encode_post_actions([]) is None
    assert _encode_post_actions(["strm", "nfo"]) == '["strm", "nfo"]'
    assert _decode_post_actions(None) is None
    assert _decode_post_actions("") is None
    assert _decode_post_actions("{坏 json") is None
    assert _decode_post_actions('"strm"') == ["strm"]
    assert _decode_post_actions('["strm","nfo"]') == ["strm", "nfo"]
    # 编码 → 解码 往返
    assert _decode_post_actions(_encode_post_actions(["refresh", "notify"])) == ["refresh", "notify"]


def test_task_out_exposes_post_actions_from_json_column(db_session):
    """ORM 只有 post_actions_json 列，响应模型要给出列表形态的 post_actions。"""
    from app.api.routes.monitor_organize import _task_out

    _source, task = _make_task(db_session, overrides={"post_actions_json": '["strm","nfo"]'})
    db_session.flush()

    payload = _task_out(task)
    assert payload.post_actions == ["strm", "nfo"]
    assert payload.clean_empty_dirs is False
    assert payload.dedupe_policy == "off"


def test_local_source_schema_requires_absolute_path():
    """source_type=local：dir_path 必须是绝对路径，且会清空 account_name。"""
    import pytest
    from pydantic import ValidationError

    from app.schemas.monitor_organize import MonitorSourceCreateIn

    ok = MonitorSourceCreateIn(
        source_type="local",
        name="本地待整理",
        account_name="quark",  # 给了也会被清空
        dir_path="/media/待整理",
    )
    assert ok.account_name == ""

    with pytest.raises(ValidationError):
        MonitorSourceCreateIn(source_type="local", name="坏路径", dir_path="media/待整理")

    with pytest.raises(ValidationError):
        MonitorSourceCreateIn(source_type="account", name="没账号", dir_path="/媒体/待整理")
