"""v2.38.4 专项回归测试：
1. 媒体库「指定文件夹重整」三独立可选开关（do_rename / do_move + target_dir / do_scrape + scrape_overwrite）+ 真实 refresh_emby；
2. GitHub Issue #4 彻底收口：综艺加更/衍生版独立归入 Season 00 (Specials) 或排除不入库（全局 / 任务级 / 实时整理 / 存量重编 / NFO 特别篇回退）。
"""

from __future__ import annotations

from types import SimpleNamespace
import xml.etree.ElementTree as ET
import pytest

from app.core.errors import ApiError
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.strm_scrape import StrmScrapeItem
from app.services import library_repair, system_settings
from app.services.library_repair import service as repair_service
from app.services.media_post import nfo as nfo_service
from app.services.monitor_organize import applier, episode_seq, renumber, runner


# ===========================================================================
# Feature A: library_repair 三开关独立组合 + 自定义 target_dir + 定向重刮削 + Emby 刷新
# ===========================================================================


def _make_drive_account(db_session, name: str = "测试夸克") -> DriveAccount:
    acc = DriveAccount(
        name=name,
        drive_type="quark",
        cookie="test=1",
        enabled=True,
        is_default=True,
        config_json="{}",
    )
    db_session.add(acc)
    db_session.flush()
    return acc


def test_library_repair_rejects_no_action_and_invalid_target_dir(db_session):
    """三开关全部关闭报 LIBRARY_REPAIR_NO_ACTION；target_dir 越界/为根报 LIBRARY_REPAIR_INVALID_TARGET_DIR。"""
    with pytest.raises(ApiError) as exc1:
        library_repair.preview_library_repair(
            db_session,
            root="/媒体库",
            do_rename=False,
            do_move=False,
            do_scrape=False,
        )
    assert exc1.value.code == "LIBRARY_REPAIR_NO_ACTION"

    for bad_target in ("/", "/媒体库/../etc", "/a/b/.."):
        with pytest.raises(ApiError) as exc2:
            library_repair.preview_library_repair(
                db_session,
                root="/媒体库",
                do_rename=False,
                do_move=True,
                target_dir=bad_target,
                do_scrape=False,
            )
        assert exc2.value.code == "LIBRARY_REPAIR_INVALID_TARGET_DIR"


def test_library_repair_three_switch_combinations_preview(db_session, fake_adapter, monkeypatch):
    """覆盖关键开关组合：纯重刮削 / 纯移动自定义 target_dir / 纯原地改名 / 三合一。"""
    acc = _make_drive_account(db_session, name="夸克组合测")
    fake_adapter.add_file("/媒体库/待整理/Inception.2010.1080p.mkv", size=2_000_000_000)
    db_session.commit()

    monkeypatch.setattr(
        repair_service,
        "_pick_account_and_adapter",
        lambda db, account_id=None, account_name=None: (acc, fake_adapter),
    )

    # 1. 纯重刮削（do_rename=False, do_move=False, do_scrape=True）
    res_scrape = library_repair.preview_library_repair(
        db_session,
        root="/媒体库/待整理",
        account_id=acc.id,
        use_tmdb=False,
        ai_enabled=False,
        do_rename=False,
        do_move=False,
        do_scrape=True,
        scrape_overwrite=True,
    )
    assert res_scrape["ok"] is True
    assert res_scrape["summary"]["scrape_only"] == 1
    assert len(res_scrape["items"]) == 1
    it0 = res_scrape["items"][0]
    assert it0["action"] == "scrape_only"
    assert it0["src_path"] == it0["dst_path"] == "/媒体库/待整理/Inception.2010.1080p.mkv"
    assert it0["selected"] is True

    # 2. 纯移动至自定义目录（do_rename=False, do_move=True, target_dir="/媒体库/精选电影"）
    res_move = library_repair.preview_library_repair(
        db_session,
        root="/媒体库/待整理",
        account_id=acc.id,
        use_tmdb=False,
        ai_enabled=False,
        do_rename=False,
        do_move=True,
        target_dir="/媒体库/精选电影",
        do_scrape=False,
    )
    assert res_move["ok"] is True
    assert res_move["target_dir"] == "/媒体库/精选电影"
    assert res_move["summary"]["move"] == 1
    assert res_move["items"][0]["action"] == "move"
    assert res_move["items"][0]["dst_path"] == "/媒体库/精选电影/Inception.2010.1080p.mkv"
    assert res_move["items"][0]["new_name"] == "Inception.2010.1080p.mkv"

    # 3. 纯原地重命名（do_rename=True, do_move=False）
    res_rename = library_repair.preview_library_repair(
        db_session,
        root="/媒体库/待整理",
        account_id=acc.id,
        use_tmdb=False,
        ai_enabled=False,
        do_rename=True,
        do_move=False,
        do_scrape=False,
    )
    assert res_rename["ok"] is True
    it_rn = res_rename["items"][0]
    # 仍在原目录 /媒体库/待整理 下，不会跨目录移动
    assert it_rn["dst_path"].startswith("/媒体库/待整理/")
    assert it_rn["action"] in ("rename_only", "same", "needs_confirm")

    # 4. 移动至自定义目录 + 重命名 + 重刮削（三合一）
    res_all = library_repair.preview_library_repair(
        db_session,
        root="/媒体库/待整理",
        account_id=acc.id,
        use_tmdb=False,
        ai_enabled=False,
        do_rename=True,
        do_move=True,
        target_dir="/媒体库/精选电影",
        do_scrape=True,
    )
    assert res_all["ok"] is True
    it_all = res_all["items"][0]
    assert it_all["dst_path"].startswith("/媒体库/精选电影/")


def test_library_repair_apply_scrape_only_and_emby_refresh(db_session, fake_adapter, monkeypatch):
    """纯重刮削 apply：不移动网盘文件，精准匹配本地 STRM 刮削并触发真实 Emby 刷新；未匹配时如实 ok=False。"""
    acc = _make_drive_account(db_session, name="夸克刮削测")
    fake_adapter.add_file("/媒体库/电影/盗梦空间 (2010)/盗梦空间 (2010).mkv", size=3_000_000_000)

    strm_row = StrmScrapeItem(
        rel_path="媒体库/电影/盗梦空间 (2010)/盗梦空间 (2010).strm",
        dir_rel="媒体库/电影/盗梦空间 (2010)",
        file_name="盗梦空间 (2010).strm",
        media_type="movie",
        title="盗梦空间",
        year=2010,
        status="pending",
    )
    db_session.add(strm_row)
    db_session.commit()

    monkeypatch.setattr(
        repair_service,
        "_pick_account_and_adapter",
        lambda db, account_id=None, account_name=None: (acc, fake_adapter),
    )

    scraped_ids: list[int] = []
    emby_refreshed_paths: list[list[str]] = []

    from app.services.strm_scrape import scraper as strm_scraper
    from app.services.media_post import refresh as media_refresh

    monkeypatch.setattr(strm_scraper, "refresh_index", lambda db: {"ok": True, "total": 1})

    def _fake_scrape_items(db, *, item_ids=None, mode="missing_only", download_images=True, **kw):
        scraped_ids.extend(item_ids or [])
        assert mode == "overwrite"
        return {"ok": True, "total": len(item_ids or []), "scraped": len(item_ids or []), "failed": 0, "skipped": 0}

    monkeypatch.setattr(strm_scraper, "scrape_items", _fake_scrape_items)

    def _fake_refresh_all(db, *, paths=None, trigger="manual", log=None):
        emby_refreshed_paths.append(list(paths or []))
        return {"targets": 1, "succeeded": 1, "failed": 0, "skipped": 0}

    monkeypatch.setattr(media_refresh, "refresh_all_enabled", _fake_refresh_all)

    preview = library_repair.preview_library_repair(
        db_session,
        root="/媒体库/电影",
        account_id=acc.id,
        use_tmdb=False,
        ai_enabled=False,
        do_rename=False,
        do_move=False,
        do_scrape=True,
        scrape_overwrite=True,
    )
    assert preview["summary"]["scrape_only"] == 1

    applied = library_repair.apply_library_repair(
        db_session,
        plan_id=preview["plan_id"],
        root="/媒体库/电影",
        account_id=acc.id,
        dry_run=False,
        refresh_strm=False,
        refresh_emby=True,
    )
    assert applied["ok"] is True
    assert applied["moved"] == 0
    assert applied["renamed"] == 0
    assert applied["scraped"] == 1
    assert scraped_ids == [strm_row.id]
    assert len(emby_refreshed_paths) == 1
    assert "/媒体库/电影/盗梦空间 (2010)" in emby_refreshed_paths[0]

    # 负面场景：删掉本地 STRM 记录再执行重刮削 -> 不允许伪绿，必须 ok=False 并说明未匹配
    db_session.delete(strm_row)
    db_session.commit()
    applied_miss = library_repair.apply_library_repair(
        db_session,
        plan_id=preview["plan_id"],
        root="/媒体库/电影",
        account_id=acc.id,
        dry_run=False,
        refresh_strm=False,
        refresh_emby=False,
        do_scrape=True,
    )
    assert applied_miss["ok"] is False
    assert applied_miss["scrape"]["ok"] is False
    assert applied_miss["scrape"]["matched"] == 0


# ===========================================================================
# Feature B: GitHub Issue #4 综艺加更/衍生版 Season 00 / Exclude 全链路
# ===========================================================================


def test_variety_extra_keyword_detection_and_zero_migration_settings(db_session):
    """验证加更/衍生版识别不误伤正片（上/下），且全局与单任务覆写零迁移持久化。"""
    assert episode_seq.is_variety_extra_file("后会友期 第3期 加更版.mp4")[0] is True
    assert episode_seq.is_variety_extra_file("后会友期 先导片.mp4")[0] is True
    assert episode_seq.is_variety_extra_file("后会友期 第3期 纯享版.mp4")[0] is True
    assert episode_seq.is_variety_extra_file("后会友期 第3期 上.mp4")[0] is False
    assert episode_seq.is_variety_extra_file("后会友期 第3期 下.mp4")[0] is False
    assert episode_seq.is_variety_extra_file("后会友期 第3期 番外篇.mp4")[0] is True
    # 自定义关键词生效
    assert episode_seq.is_variety_extra_file("后会友期 第3期 特别企划.mp4", extra_keywords=["特别企划"])[0] is True
    assert episode_seq.is_variety_extra_file("后会友期 第3期 特别企划.mp4", extra_keywords=[])[0] is False

    # 全局持久化
    g_policy, g_kws = system_settings.update_variety_extra_config(
        db_session,
        policy="season00",
        keywords=["特别企划", "超前营业"],
    )
    db_session.commit()
    assert g_policy == "season00"
    assert g_kws == ["特别企划", "超前营业"]

    # 单任务覆盖优先级 > 全局，且关键词合并去重
    system_settings.set_task_variety_extra_override(
        db_session,
        task_id=42,
        policy="exclude",
        keywords=["未公开"],
        policy_set=True,
        keywords_set=True,
    )
    db_session.commit()
    eff_policy, eff_kws = system_settings.resolve_task_variety_extra_config(db_session, 42)
    assert eff_policy == "exclude"
    assert set(eff_kws) == {"特别企划", "超前营业", "未公开"}

    # 未配置覆盖的任务自动继承全局
    eff_policy2, eff_kws2 = system_settings.resolve_task_variety_extra_config(db_session, 99)
    assert eff_policy2 == "season00"
    assert eff_kws2 == ["特别企划", "超前营业"]


def test_variety_runner_season00_and_exclude_policies(db_session, fake_adapter):
    """实时监控整理：加更版在 season00 下归入 Season 00 + S00E...，在 exclude 下跳过不入库；正片不受影响。"""
    base = "/待整理/综艺特辑"
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 上.mp4")
    fake_adapter.add_file(f"{base}/后会友期/后会友期 第3期 加更版.mp4")

    def _create_task(name: str, extra_policy: str):
        src = MonitorSource(
            name=f"src-{name}",
            account_name="quark",
            dir_path=base,
            recursive=True,
            poll_seconds=600,
            enabled=True,
        )
        db_session.add(src)
        db_session.flush()
        task = MonitorOrganizeTask(
            name=name,
            source_id=src.id,
            target_root="/媒体库",
            mode="dry_run",
            conflict_policy="skip",
            action_type="move",
            media_type="tv",
            dir_layout="auto",
            use_tmdb=False,
            ai_enabled=False,
            period_tag=True,
            variety_episode_mode="slot",
            enabled=True,
        )
        db_session.add(task)
        db_session.flush()
        system_settings.set_task_variety_extra_override(
            db_session, task.id, policy=extra_policy, policy_set=True
        )
        db_session.commit()
        return task

    # 1) season00 模式
    t_s00 = _create_task("后会友期-season00", "season00")
    run_s00 = runner.run_task(db_session, t_s00, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    by_name_s00 = {it.origin_name: it for it in run_s00.items}
    main_it = by_name_s00["后会友期 第3期 上.mp4"]
    extra_it = by_name_s00["后会友期 第3期 加更版.mp4"]
    assert main_it.season == 1
    assert "Season 01" in (main_it.target_dir or "") or "Season 1" in (main_it.target_dir or "")
    assert "S01E0301" in (main_it.target_name or "")
    assert extra_it.season == 0
    assert "Season 00" in (extra_it.target_dir or "") or "Season 0" in (extra_it.target_dir or "")
    assert "S00E0340" in (extra_it.target_name or "")

    # 2) exclude 模式
    t_exc = _create_task("后会友期-exclude", "exclude")
    run_exc = runner.run_task(db_session, t_exc, mode="dry_run", adapter=fake_adapter)
    db_session.commit()
    by_name_exc = {it.origin_name: it for it in run_exc.items}
    assert by_name_exc["后会友期 第3期 上.mp4"].action == "move"
    assert by_name_exc["后会友期 第3期 加更版.mp4"].action == "none"
    assert by_name_exc["后会友期 第3期 加更版.mp4"].status == "skipped"


def test_renumber_variety_season00_and_exclude(db_session, monkeypatch):
    """存量综艺重编：season00 把加更版改名 S00E... 并移入同级 Season 00；exclude 跳过不改不移。"""
    season1_dir = "/媒体库/电视剧/综艺/后会友期/Season 1"
    specials_dir = "/媒体库/电视剧/综艺/后会友期/Season 00"
    dir_files: dict[str, list[dict]] = {
        "fid_root": [{"fid": "fid_s1", "name": "Season 1", "dir": True}],
        "fid_s1": [
            {"fid": "f1", "name": "后会友期.S01E03.第3期.上.mp4", "dir": False},
            {"fid": "f2", "name": "后会友期.S01E03.第3期.加更版.mp4", "dir": False},
        ],
        "fid_s00": [],
    }
    path_fids = {
        "/媒体库/电视剧/综艺/后会友期": "fid_root",
        season1_dir: "fid_s1",
        specials_dir: "fid_s00",
    }

    class _FakeAdapter:
        account_name = "测试夸克"
        is_active = True

        def init(self):
            return True

        def ls_dir(self, fid):
            return {"data": {"list": list(dir_files.get(fid, []))}}

        def rename(self, fid, new_name):
            for items in dir_files.values():
                for it in items:
                    if it["fid"] == fid:
                        it["name"] = new_name
                        return {"code": 0}
            return {"code": 0}

        def move_files(self, fids, target_fid):
            for fid in fids:
                moved_row = None
                for k, items in dir_files.items():
                    for idx, it in enumerate(items):
                        if it["fid"] == fid:
                            moved_row = items.pop(idx)
                            break
                    if moved_row:
                        break
                if moved_row:
                    dir_files.setdefault(target_fid, []).append(moved_row)
            return {"code": 0}

    fake = _FakeAdapter()

    class _FakeDbMgr:
        def __init__(self, db, no_login=False):
            self.manager = SimpleNamespace(
                get_adapter=lambda n: fake,
                get_default_adapter=lambda: fake,
            )

        def get_adapter_for_task(self, task, allow_inactive=False):
            return fake

    monkeypatch.setattr(renumber, "DatabaseAccountManager", _FakeDbMgr)
    monkeypatch.setattr(applier, "path_to_fid", lambda adapter, p: path_fids.get(p))
    monkeypatch.setattr(applier, "ensure_dir_path", lambda adapter, p, cache=None, create=True: path_fids.get(p, "fid_s00"))
    monkeypatch.setattr(applier, "verify_move_landed", lambda adapter, dst_fid, **kw: (True, "ok"))

    # 1. exclude 策略（dry_run）：加更版计入 excluded 且不改名
    res_exc = renumber.renumber_variety(
        db_session,
        root="/媒体库/电视剧/综艺/后会友期",
        account_name="测试夸克",
        dry_run=True,
        strategy="slot",
        extra_policy="exclude",
    )
    assert res_exc["ok"] is True
    assert res_exc["excluded"] == 1
    assert res_exc["changed"] == 1
    assert any(it.get("action") == "excluded" and "加更版" in it["old"] for it in res_exc["items"])

    # 2. season00 策略真实执行：正片留在 Season 1 改 S01E0301，加更版改 S00E0340 并移入 Season 00
    res_s00 = renumber.renumber_variety(
        db_session,
        root="/媒体库/电视剧/综艺/后会友期",
        account_name="测试夸克",
        dry_run=False,
        strategy="slot",
        extra_policy="season00",
    )
    assert res_s00["ok"] is True
    assert res_s00["failed"] == 0
    assert res_s00["changed"] == 2
    assert res_s00["moved_to_specials"] == 1
    assert [it["name"] for it in dir_files["fid_s1"]] == ["后会友期.S01E0301.第3期.上.mp4"]
    assert [it["name"] for it in dir_files["fid_s00"]] == ["后会友期.S00E0340.第3期.加更版.mp4"]


def test_season00_variety_nfo_fallback_lookup():
    """Season 00 综艺加更版写 NFO 时，自动回退查原季真实期号 TMDB 简介，但落盘保留 <season>0</season> 与 <lockdata>true</lockdata>。"""
    item = SimpleNamespace(
        season=0,
        original_season=1,
        episode=340,
        title="后会友期",
        tmdb_id=999001,
        target_name="后会友期.S00E0340.第3期.加更版.mp4",
        origin_name="后会友期 第3期 加更版.mp4",
    )
    details = {
        "id": 999001,
        "name": "后会友期",
        "original_name": "后会友期",
        "first_air_date": "2026-01-01",
        "overview": "综艺总简介",
        "seasons_full": [
            {
                "season_number": 1,
                "episodes": [
                    {
                        "episode_number": 3,
                        "name": "老友重聚",
                        "overview": "第3期正片真实简介",
                        "air_date": "2026-01-15",
                        "still_path": "/still_ep3.jpg",
                    }
                ],
            }
        ],
    }
    xml_bytes = nfo_service.render_episode_nfo(item, details)
    root = ET.fromstring(xml_bytes)
    assert root.findtext("season") == "0"
    assert root.findtext("episode") == "340"
    assert root.findtext("plot") == "第3期正片真实简介"
    assert root.findtext("lockdata") == "true"
    assert "加更版" in (root.findtext("title") or "")
