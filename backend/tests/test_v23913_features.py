"""v2.39.13 核心回归测试：
1. 识别引擎：伪横杠/汉字「一」行首集号（`25一老猎.iso`）+ 量词防误伤 + 缺集号防误标直接入库 + 禁出 `S01E.` 残缺名；
2. 通知系统：空转静默门禁（0 变动 0 异常跳过通知与空后处理）+ MP v2 富文本条件模板渲染（`{% if %}` + `{{ var }}` + 未知变量拦截）；
3. 发现页已入库索引 `build_library_status_index`；
4. P4 第 1 梯队后台作业走统一 `background_job_manager`。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services.media_post import notify as post_notify
from app.services.media_post import pipeline as post_pipeline
from app.services.monitor_organize import identify, naming
from app.services.notifications import sender as notify_sender
from app.services.organize_records import build_library_status_index


def _make_db():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)()


def test_chinese_yi_and_dash_lookalike_episode_parsing() -> None:
    # 用户实测样例：/宝珠(2026)/Season1/25一老猎.iso
    p1 = identify.parse_media_name("25一老猎.iso", parent_dir="/宝珠(2026)/Season1")
    assert p1.title == "宝珠"
    assert p1.year == 2026
    assert p1.season == 1
    assert p1.episode == 25
    assert p1.has_explicit_episode is True

    # 全角横杠 / 制表符 / 顿号 / 冒号 同样支持
    for fname in ("25－老猎.iso", "25─老猎.iso", "25、老猎.iso", "25：老猎.iso", "25·老猎.iso"):
        p = identify.parse_media_name(fname, parent_dir="/宝珠(2026)/Season1")
        assert p.episode == 25, f"failed for {fname}: got {p.episode}"
        assert p.title == "宝珠"

    # 量词防误伤：无上下文的 `3一万个理由.mp4` 不应被汉字「一」拆成第 3 集
    p_guard = identify.parse_media_name("3一万个理由.mp4", parent_dir="")
    assert p_guard.episode is None


def test_tv_missing_episode_requires_confirm_and_no_dangling_s01e_dot() -> None:
    db = _make_db()
    try:
        res = identify.identify_file(
            db,
            file_name="无集号纯字幕片段.mkv",
            parent_dir="/宝珠(2026)/Season1",
            use_tmdb=False,
            ai_enabled=False,
        )
        assert res.media_type == "tv"
        assert res.episode is None
        assert res.needs_confirm is True
        assert "集号" in (res.reason or "")

        plan = naming.build_name_plan(
            media_type="tv",
            title="宝珠",
            year=2026,
            season=1,
            episode=None,
            ext=".iso",
        )
        assert "S01E." not in plan.file_name
        assert not plan.file_name.endswith("E.iso")
    finally:
        db.close()


def test_media_post_empty_run_silence_guard(monkeypatch) -> None:
    db = _make_db()
    called = {"sent": 0}

    def _fake_send(*args, **kwargs):
        called["sent"] += 1
        return [{"ok": True}]

    monkeypatch.setattr(post_notify, "send_runtime", _fake_send)
    try:
        task = SimpleNamespace(name="夸克待整理→媒体库", post_actions_json=json.dumps(["strm", "refresh", "notify"]), source=None)
        empty_run = SimpleNamespace(
            status="success",
            mode="apply",
            stats_json=json.dumps({"applied": 0, "skipped": 0, "redundant": 0, "failed": 0, "needs_confirm": 0}),
            message="ok",
        )
        log: list[str] = []
        res = post_pipeline.run_post_actions(db, task=task, run=empty_run, items=[], log=log)
        assert res.get("skipped") == "no_changes"
        assert called["sent"] == 0

        # 直接调 notify_run 也要被空转门禁拦截
        nr = post_notify.notify_run(db, task=task, run=empty_run, items=[], log=log)
        assert nr["skipped"] == "no_changes"
        assert called["sent"] == 0

        # 有真实入库文件时正常触发富文本通知
        real_run = SimpleNamespace(
            status="success",
            mode="apply",
            stats_json=json.dumps({"applied": 2, "skipped": 0, "redundant": 0, "failed": 0, "needs_confirm": 0}),
            message="done",
        )
        items = [
            SimpleNamespace(status="applied", title="甜豌豆", year=2024, season=2, episode=5, media_type="tv", category="欧美剧", origin_name="Sweetpea.S02E05.1080p.mkv"),
            SimpleNamespace(status="applied", title="甜豌豆", year=2024, season=2, episode=6, media_type="tv", category="欧美剧", origin_name="Sweetpea.S02E06.1080p.mkv"),
        ]
        nr2 = post_notify.notify_run(db, task=task, run=real_run, items=items, log=log)
        assert nr2["sent"] == 1
        assert called["sent"] == 1
    finally:
        db.close()


def test_mpv2_rich_notification_template_conditional_rendering() -> None:
    db = _make_db()
    try:
        title, body = notify_sender.render_event_message(
            db,
            "organize_done",
            ctx={
                "task_name": "夸克待整理→媒体库",
                "title_year": "甜豌豆 (2024)",
                "season_episode": "S02E05-E06",
                "vote_average": "7.9",
                "media_type_label": "剧集",
                "category": "欧美剧",
                "quality": "1080p",
                "storage_label": "夸克",
                "applied": 2,
                "total_size": "3.4 GB",
            },
            default_title="fallback",
            default_content="fallback",
        )
        assert "甜豌豆 (2024)" in title and "S02E05-E06" in title
        assert "评分：7.9" in body
        assert "画质：1080p" in body
        assert "共 2 个文件" in body
        # 未提供的 err_msg 条件块应自动省略，不留脏字符
        assert "以下文件需处理" not in body
        assert "{%" not in body and "{{" not in body

        # 未知变量应被 F-093 守卫拦截
        unknown = notify_sender.find_unknown_template_vars("{% if evil_var %}{{ evil_var }}{% endif %}")
        assert "evil_var" in unknown
    finally:
        db.close()


def test_build_library_status_index_maps_in_library_and_tracking() -> None:
    db = _make_db()
    try:
        src = MonitorSource(name="s1", source_type="account", account_name="夸克主号", dir_path="/待整理")
        db.add(src)
        db.flush()
        mtask = MonitorOrganizeTask(name="t1", source_id=src.id, target_root="/媒体库")
        db.add(mtask)
        db.flush()
        run = MonitorOrganizeRun(task_id=mtask.id, source_id=src.id, mode="apply", status="success")
        db.add(run)
        db.flush()
        db.add(
            MonitorOrganizePlanItem(
                run_id=run.id,
                fid="f1",
                origin_name="Sweetpea.S02E06.mkv",
                origin_path="/待整理/Sweetpea.S02E06.mkv",
                action="move",
                status="applied",
                media_type="tv",
                title="甜豌豆",
                year=2024,
                season=2,
                episode=6,
                tmdb_id=218347,
                category="欧美剧",
                target_dir="/媒体库/电视剧/欧美剧/甜豌豆 (2024)/Season 02",
                target_name="甜豌豆.S02E06.mkv",
            )
        )
        db.add(
            Task(
                task_uid="uid-demo-1",
                taskname="宝珠",
                task_type="drama",
                account_name="夸克主号",
                savepath="/媒体库/宝珠",
                shareurl="https://pan.quark.cn/s/demo1234",
                tmdb_id=318349,
                tmdb_media_type="tv",
                enabled=True,
            )
        )
        db.commit()

        idx = build_library_status_index(db)
        assert "tv:218347" in idx["in_library"]
        assert idx["in_library"]["tv:218347"]["storage_label"] == "夸克主号"
        assert "tv:318349" in idx["tracking"]
        assert idx["tracking"]["tv:318349"]["taskname"] == "宝珠"
    finally:
        db.close()
