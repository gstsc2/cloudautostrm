"""回归测试：真实网盘联调暴露的两处硬伤（分组用父目录名、分类目标多段）。

样本取自用户真实网盘 `/媒体库`（只读联调时抓到的目录结构）：
- `/媒体库/电视剧/综艺/后会友期/2026.10.22_第1期_4K.mp4` 等 34 个综艺文件
- `/媒体库/惊声尖叫7 (2026) {tmdb-1159559}/惊声尖叫7.2026.mkv`
"""

from __future__ import annotations

from sqlalchemy import select

from app.models.category_rule import CategoryRule
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.services.monitor_organize import classify, identify, naming, runner

SOURCE_DIR = "/媒体库"
TARGET_DIR = "/媒体库"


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
        name="真实网盘 dry-run",
        source_id=source.id,
        target_root=TARGET_DIR,
        mode="dry_run",
        conflict_policy="skip",
        action_type="move",
        media_type="auto",
        use_tmdb=False,  # 单测不联网：只用规则阶 + 分类兜底
        ai_enabled=False,
        enabled=True,
    )
    db.add(task)
    db.flush()
    return task


def _variety_paths() -> list[str]:
    """用户网盘里真实存在的综艺文件名（同一期有 原版/沉浸版/加更版/抢鲜版 + 上下分段）。"""
    names = [
        "11.26上.mp4",
        "11.26下.mp4",
        "2026.10.22_第1期_4K.mp4",
        "2026.10.22_沉浸版第1期_4K.mp4",
        "2026.10.22_第2期_4K.mp4",
        "2026.10.23_加更版第1期_4K.mp4",
        "2026.10.23_抢鲜版第1期_4K.mp4",
        "2026.10.29_第3期（上）_4K.mp4",
        "2026.10.29_第3期（下）_4K.mp4",
        "2026.10.30_沉浸版第3期（上）_4K.mp4",
        "2026.10.30_沉浸版第3期（下）_4K.mp4",
    ]
    return [f"{SOURCE_DIR}/电视剧/综艺/后会友期/{name}" for name in names]


def test_work_title_from_parent_skips_structural_dirs():
    """作品名取父目录名，且跳过 Season / 分类 / 库根这类结构目录。"""
    assert identify.work_title_from_parent("电视剧/综艺/后会友期") == "后会友期"
    # 作品目录里再套一层季目录时继续上溯
    assert identify.work_title_from_parent("电视剧/综艺/后会友期/Season 01") == "后会友期"
    # 带装饰的作品目录要去掉 (2026) 与 {tmdb-…}
    assert identify.work_title_from_parent("惊声尖叫7 (2026) {tmdb-1159559}") == "惊声尖叫7"
    # 只有分类层时不能把分类名当作品名
    assert identify.work_title_from_parent("电视剧/综艺") == ""
    assert identify.work_title_from_parent("") == ""


def test_default_rules_use_multi_segment_targets(db_session):
    """默认分类规则的目标是多段路径（电影/…、电视剧/…），和用户网盘真实结构一致。"""
    classify.load_rules(db_session, create_defaults=True)
    db_session.commit()

    movie_targets = [rule.target for rule in classify.load_rules(db_session, media_type="movie")["movie"]]
    assert "电影/动画电影" in movie_targets
    assert "电影/国语电影" in movie_targets
    assert "电影/外语电影" in movie_targets  # 兜底规则必须带类型层

    tv_targets = [rule.target for rule in classify.load_rules(db_session, media_type="tv")["tv"]]
    for expected in (
        "电视剧/综艺",
        "电视剧/日韩剧",
        "电视剧/欧美剧",
        "电视剧/国漫",
        "电视剧/国产剧",
        "电视剧/纪录片",
        "电视剧/日番",
        "电视剧/儿童",
        "电视剧/未分类",
    ):
        assert expected in tv_targets


def test_legacy_single_segment_rules_are_upgraded(db_session):
    """旧版单段默认规则升级成多段；用户自己改过的规则一律不动。"""
    db_session.add(
        CategoryRule(media_type="movie", name="华语电影", target="华语电影", match_json="{}", sort_order=0)
    )
    db_session.add(
        CategoryRule(media_type="movie", name="外语电影", target="外语电影", match_json="{}", sort_order=1)
    )
    db_session.commit()

    classify.upgrade_legacy_defaults(db_session)
    db_session.commit()

    targets = sorted(rule.target for rule in db_session.scalars(select(CategoryRule).where(CategoryRule.media_type == "movie")))
    assert "电影/外语电影" in targets

    # 用户改过的规则不能被动：只要有一条不是旧默认值，就整组保留
    db_session.execute(select(CategoryRule))
    for rule in db_session.scalars(select(CategoryRule).where(CategoryRule.media_type == "tv")):
        db_session.delete(rule)
    db_session.add(CategoryRule(media_type="tv", name="我的自定义", target="我的剧", match_json="{}", sort_order=0))
    db_session.commit()
    classify.upgrade_legacy_defaults(db_session)
    db_session.commit()
    tv_targets = [rule.target for rule in db_session.scalars(select(CategoryRule).where(CategoryRule.media_type == "tv"))]
    assert tv_targets == ["我的剧"]


def test_variety_group_plan_from_real_folder(db_session, fake_adapter):
    """真实综艺目录：1 个作品、identify 成 episode、目标落 电视剧/综艺/后会友期/Season 01。"""
    paths = _variety_paths() + [f"{SOURCE_DIR}/惊声尖叫7 (2026) {{tmdb-1159559}}/惊声尖叫7.2026.mkv"]
    _build(fake_adapter, paths)
    source = _make_source(db_session)
    task = _make_task(db_session, source)

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    assert run.status == "success"
    items = run.items
    assert len(items) == len(paths)

    variety_items = [item for item in items if (item.origin_name or "").startswith(("11.26", "2026."))]
    assert len(variety_items) == len(_variety_paths())
    for item in variety_items:
        # R2-98: 缺少明确期号/集号的纯日期分片文件（如 11.26上.mp4）按安全策略标 needs_confirm，其余为 planned
        if (item.origin_name or "").startswith("11.26"):
            assert item.status == "needs_confirm", item.reason
        else:
            assert item.status == "planned", item.reason
        assert item.media_type == "tv"
        assert item.title == "后会友期"
        assert item.target_dir == "电视剧/综艺/后会友期/Season 01"
    # 同一期的多个版本/上下分段不能撞到同一个目标名
    targets = [(item.target_dir, item.target_name) for item in variety_items]
    assert len(set(targets)) == len(targets)

    movie_items = [item for item in items if not (item.origin_name or "").startswith(("11.26", "2026."))]
    assert len(movie_items) == 1
    movie = movie_items[0]
    assert movie.media_type == "movie"
    assert movie.title == "惊声尖叫7"
    assert movie.target_dir == "电影/外语电影/惊声尖叫7 (2026)"

    import json

    stats = json.loads(run.stats_json)
    assert stats["works"] == 2
    assert stats["movies"] == 1 and stats["tv"] == 1


def test_needs_confirm_items_stay_in_later_plans(db_session, fake_adapter):
    """上一轮留成 needs_confirm 的文件，下一轮计划里必须还在（不能凭空消失）。"""
    path = f"{SOURCE_DIR}/无法识别的孩子.mkv"
    _build(fake_adapter, [path])
    source = _make_source(db_session)
    task = _make_task(db_session, source)

    first = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert [item.status for item in first.items] == ["needs_confirm"]
    # 待确认项必须是「不动网盘」的空动作行
    assert first.items[0].action == "none"

    # 记录状态也要落成 needs_confirm，否则下一轮扫描看起来像「已处理」
    record = db_session.scalars(select(MonitorFileRecord)).one()
    assert record.status == "needs_confirm"

    second = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    assert len(second.items) == 1
    assert second.items[0].origin_name == "无法识别的孩子.mkv"
    assert second.items[0].status == "needs_confirm"
    assert second.items[0].action == "none"


def test_apply_requires_successful_dry_run(db_session):
    """apply 安全阀：没有成功的 dry_run 记录时不允许真实执行。"""
    from app.api.routes.monitor_organize import _latest_successful_dry_run

    source = _make_source(db_session)
    task = _make_task(db_session, source)
    db_session.commit()

    assert _latest_successful_dry_run(db_session, task.id) is None

    runner.create_run(db_session, task, mode="dry_run")
    db_session.commit()
    # 还卡在 running 的 dry-run 不算数
    assert _latest_successful_dry_run(db_session, task.id) is None

    from app.models.monitor_organize_run import MonitorOrganizeRun

    run = db_session.scalars(
        select(MonitorOrganizeRun).where(MonitorOrganizeRun.task_id == task.id).order_by(MonitorOrganizeRun.id.desc())
    ).first()
    run.status = "success"
    db_session.commit()
    assert _latest_successful_dry_run(db_session, task.id) is not None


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


def test_category_rule_target_is_relative_multi_segment():
    """naming 拿到多段分类目标时按段展开，不会把「/」洗掉。"""
    plan = naming.build_name_plan(
        media_type="tv",
        title="后会友期",
        year=None,
        season=1,
        episode=3,
        ext=".mp4",
        category="电视剧/综艺",
        templates=naming.NamingTemplates(),
        suffix_tags=["上"],
    )
    assert plan.rel_dir == "电视剧/综艺/后会友期/Season 01"
    assert plan.file_name == "后会友期.S01E03.上.mp4"


def test_media_type_from_path_prior():
    """路径强先验：/综艺/ /电视剧/ /电影/ 直接定类型；库根不给结论。"""
    assert identify.media_type_from_path("/媒体库/电视剧/综艺/后会友期") == "tv"
    assert identify.media_type_from_path("/媒体库/电影/动画电影") == "movie"
    assert identify.media_type_from_path("/媒体库/国漫/某番") == "tv"
    assert identify.media_type_from_path("/媒体库") is None
    assert identify.media_type_from_path("") is None


def test_scattered_files_use_scan_root_name(db_session, fake_adapter):
    """scan_root 根下散落的文件：作品名取 scan_root 目录名，且按 /综艺/ 路径判成剧集。

    这就是现网把 34 集综艺拆成 24 部「电影」、标题变成日期+版本词的那个场景。
    """
    root = "/媒体库/电视剧/综艺/后会友期"
    names = ["2026.10.22_第1期_4K.mp4", "2026.10.22_沉浸版第1期_4K.mp4", "2026.10.29_第3期（上）_4K.mp4"]
    _build(fake_adapter, [f"{root}/{name}" for name in names])
    source = MonitorSource(
        name="综艺根目录",
        account_name="fake",
        dir_path=root,
        recursive=True,
        poll_seconds=3600,
        enabled=False,
    )
    db_session.add(source)
    db_session.flush()
    task = _make_task(db_session, source)

    run = runner.run_task(db_session, task, mode="dry_run", adapter=fake_adapter)
    db_session.commit()

    assert run.status == "success"
    assert len(run.items) == len(names)
    for item in run.items:
        assert item.media_type == "tv"
        assert item.title == "后会友期"
        assert item.status == "planned", item.reason
        assert item.target_dir == "电视剧/综艺/后会友期/Season 01"
    assert len({item.target_name for item in run.items}) == len(names)


def test_match_rule_by_path_prefers_category_directory(db_session):
    """路径先验的规则匹配：父路径里出现分类目录名（综艺/韩剧）就选中对应规则。"""
    classify.load_rules(db_session, create_defaults=True)
    db_session.commit()
    rules = classify.load_rules(db_session, media_type="tv")["tv"]
    rule = classify.match_rule_by_path(rules, classify.path_segments("/媒体库/电视剧/综艺/后会友期"))
    assert rule is not None and rule.target == "电视剧/综艺"
    rule2 = classify.match_rule_by_path(rules, classify.path_segments("/媒体库/电视剧/日韩剧/某剧"))
    assert rule2 is not None and rule2.target == "电视剧/日韩剧"
    assert classify.match_rule_by_path(rules, classify.path_segments("/媒体库/未知目录")) is None
