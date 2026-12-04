"""v2.41.1 回归测试：库内重整综艺改名/去套娃/自定义目录补 Season + 综艺重编兼容原始日期散文件与 date_seq。"""

from __future__ import annotations

from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.services.library_repair import service as repair_svc
from app.services.monitor_organize import episode_seq, identify, renumber


def _make_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


_SAMPLE_FILES = [
    {"fid": "f01", "name": "2026-10-01 先导片上 2160p 60fps.mp4"},
    {"fid": "f02", "name": "2026-10-01 先导片下 2160p 60fps.mp4"},
    {"fid": "f03", "name": "2026-10-10 第1期上 2160p 60fps.mp4"},
    {"fid": "f04", "name": "2026-10-10 第1期下 2160p 60fps.mp4"},
    {"fid": "f05", "name": "2026-10-11 第1期加更 2160p 60fps.mp4"},
    {"fid": "f06", "name": "2026-10-12 第1期还有加更 2160p 60fps.mp4"},
    {"fid": "f07", "name": "2026-10-24 第3期上 2160p 60fps.mp4"},
    {"fid": "f08", "name": "2026-10-24 第3期下 2160p 60fps.mp4"},
    {"fid": "f09", "name": "2026-10-25 第3期超前彩蛋 2160p 60fps.mp4"},
    {"fid": "f10", "name": "2026-12-04 第9期超前彩蛋 2160p 60fps.mp4"},
]


def test_parse_variety_tags_new_chinese_variants_and_pilot_part():
    t_pilot = identify.parse_variety_tags("2026-10-01 先导片上 2160p 60fps.mp4")
    assert t_pilot["version_tag"] == "先导片"
    assert t_pilot["part"] == "上"
    assert t_pilot["date_period"] == 20261001
    assert t_pilot["period_no"] == 0

    t_pilot_nodate = identify.parse_variety_tags("现在就出发 先导片下.mp4")
    assert t_pilot_nodate["version_tag"] == "先导片"
    assert t_pilot_nodate["part"] == "下"

    t_more = identify.parse_variety_tags("2026-10-12 第1期还有加更 2160p.mp4")
    assert t_more["version_tag"] == "还有加更"
    assert t_more["period_no"] == 1
    assert episode_seq.compute_variety_slot_episode(1, 20261012, "", "还有加更") == 145
    assert episode_seq.compute_variety_slot_episode(1, 20261011, "", "加更") == 140

    t_egg = identify.parse_variety_tags("2026-10-25 第3期超前彩蛋 2160p.mp4")
    assert t_egg["version_tag"] == "超前彩蛋"
    assert t_egg["period_no"] == 3
    assert episode_seq.compute_variety_slot_episode(3, 20261025, "", "超前彩蛋") == 358


def test_renumber_plan_dir_handles_raw_variety_files_date_seq_and_slot():
    # 1) date_seq：原生兼容无 SxxExx 原始散文件，严格按发布时间排序且幂等
    plan = renumber._plan_dir(
        _SAMPLE_FILES,
        strategy="date_seq",
        extra_policy="same_season",
        cur_dir="/影视/综艺/现在就出发",
        season_override=4,
    )
    assert len(plan) == len(_SAMPLE_FILES)
    assert all(p["changed"] for p in plan)
    new_names = [p["new"] for p in plan]
    assert len(set(new_names)) == len(_SAMPLE_FILES)
    assert new_names[0].startswith("现在就出发.S04E01.2026-10-01.先导片.上.")
    assert new_names[1].startswith("现在就出发.S04E02.2026-10-01.先导片.下.")
    assert new_names[2].startswith("现在就出发.S04E03.2026-10-10.第1期.上.")
    assert new_names[4].startswith("现在就出发.S04E05.2026-10-11.第1期.加更.")
    assert new_names[5].startswith("现在就出发.S04E06.2026-10-12.第1期.还有加更.")
    assert new_names[-1].startswith("现在就出发.S04E10.2026-12-04.第9期.超前彩蛋.")

    # 第二遍对结果再跑一次应 100% 幂等（changed == 0）
    second_input = [{"fid": p["fid"], "name": p["new"]} for p in plan]
    plan2 = renumber._plan_dir(
        second_input,
        strategy="date_seq",
        extra_policy="same_season",
        cur_dir="/影视/综艺/现在就出发",
        season_override=4,
    )
    assert sum(1 for p in plan2 if p["changed"]) == 0

    # 2) slot：原始散文件也支持槽位编号且零撞号
    plan_slot = renumber._plan_dir(
        _SAMPLE_FILES,
        strategy="slot",
        extra_policy="same_season",
        cur_dir="/影视/综艺/现在就出发 (2023)/Season 04",
    )
    by_fid = {p["fid"]: p["new"] for p in plan_slot}
    assert by_fid["f01"].startswith("现在就出发.S04E0001.")
    assert by_fid["f02"].startswith("现在就出发.S04E0010.")
    assert by_fid["f03"].startswith("现在就出发.S04E0101.")
    assert by_fid["f04"].startswith("现在就出发.S04E0110.")
    assert by_fid["f05"].startswith("现在就出发.S04E0140.")
    assert by_fid["f06"].startswith("现在就出发.S04E0145.")
    assert by_fid["f09"].startswith("现在就出发.S04E0358.")
    assert len(set(by_fid.values())) == len(_SAMPLE_FILES)

    # 3) extra_policy="season00"：先导片/加更/还有加更/超前彩蛋归入 Season 00
    plan_s00 = renumber._plan_dir(
        _SAMPLE_FILES,
        strategy="date_seq",
        extra_policy="season00",
        cur_dir="/影视/综艺/现在就出发 (2023)/Season 04",
    )
    specials = [p for p in plan_s00 if p.get("move_to_specials")]
    mains = [p for p in plan_s00 if not p.get("move_to_specials")]
    assert len(specials) == 6
    assert all(p["target_dir"] == "/影视/综艺/现在就出发 (2023)/Season 00" for p in specials)
    assert all(".S00E" in p["new"] for p in specials)
    assert len(mains) == 4
    assert [p["new"].split(".")[1] for p in mains] == ["S04E01", "S04E02", "S04E03", "S04E04"]


def test_library_repair_category_dedup_and_custom_target_season_dir():
    assert repair_svc._dedup_category_against_root("/影视/综艺", "电视剧/综艺") == ""
    assert repair_svc._dedup_category_against_root("/媒体库/电视剧/综艺", "电视剧/综艺") == ""
    assert repair_svc._dedup_category_against_root("/影视/电视剧", "电视剧/综艺") == "综艺"
    assert repair_svc._dedup_category_against_root("/媒体库", "电视剧/综艺") == "电视剧/综艺"

    assert (
        repair_svc._resolve_custom_target_dir(
            "/影视/综艺/现在就出发 (2023)",
            media_type="tv",
            season_folder="Season 04",
            do_rename=True,
        )
        == "/影视/综艺/现在就出发 (2023)/Season 04"
    )
    assert (
        repair_svc._resolve_custom_target_dir(
            "/影视/综艺/现在就出发 (2023)/Season 04",
            media_type="tv",
            season_folder="Season 04",
            do_rename=True,
        )
        == "/影视/综艺/现在就出发 (2023)/Season 04"
    )
    assert (
        repair_svc._resolve_custom_target_dir(
            "/影视/综艺/现在就出发 (2023)",
            media_type="tv",
            season_folder="Season 04",
            do_rename=False,
        )
        == "/影视/综艺/现在就出发 (2023)"
    )


def test_library_repair_preview_variety_inplace_rename_and_archive_paths():
    db = _make_session()

    fake_files = [
        {
            "fid": item["fid"],
            "name": item["name"],
            "full_path": f"/影视/综艺/现在就出发/{item['name']}",
            "rel_path": item["name"],
            "size": 2_000_000_000,
        }
        for item in _SAMPLE_FILES
    ]

    def _fake_identify(
        _db,
        *,
        file_name: str,
        parent_dir: str = "",
        directory_title: str = "",
        path_hint: str = "",
        media_type_hint: str = "auto",
        use_tmdb: bool = True,
        ai_enabled: bool = True,
    ):
        # 复现真实场景：先导片被 TMDB 错配为 S00E131，其余第1期上/下/加更都撞 S04E01
        is_pilot = "先导片" in file_name
        return identify.IdentifyResult(
            media_type="tv",
            title="现在就出发",
            year=2023,
            season=0 if is_pilot else 4,
            episode=131 if is_pilot else 1,
            tmdb_id=231620,
            stage="tmdb",
            confidence=0.95,
            needs_confirm=False,
            is_variety=True,
            details={"genre_ids": [10764], "origin_country": ["CN"]},
            reason="mock_tmdb",
        )

    class _DummyAdapter:
        account_name = "移动云盘"

    with (
        patch.object(repair_svc, "_scan_remote_video_files", return_value=fake_files),
        patch.object(identify, "identify_file", side_effect=_fake_identify),
    ):
        # 场景 1：仅改名（do_move=False, do_rename=True, include_variety=True）—— 绝不再是 same 10！
        res_inplace = repair_svc.preview_library_repair(
            db,
            root="/影视/综艺",
            scope="/影视/综艺/现在就出发",
            include_variety=True,
            variety_mode="date_seq",
            variety_extra_policy="same_season",
            do_rename=True,
            do_move=False,
            adapter_override=_DummyAdapter(),
        )
        assert res_inplace["summary"]["rename_only"] == len(_SAMPLE_FILES)
        assert res_inplace["summary"]["same"] == 0
        assert res_inplace["summary"]["conflict"] == 0
        dst_names = [it["new_name"] for it in res_inplace["items"]]
        assert all("S00E131" not in n for n in dst_names)
        assert any(n.startswith("现在就出发.S04E01.2026-10-01.先导片.上.") for n in dst_names)
        assert len(set(dst_names)) == len(_SAMPLE_FILES)

        # 场景 2：改名 + 标准归档（target_dir=None）—— 严禁套娃 /影视/综艺/电视剧/综艺/
        res_std = repair_svc.preview_library_repair(
            db,
            root="/影视/综艺",
            scope="/影视/综艺/现在就出发",
            include_variety=True,
            variety_mode="date_seq",
            variety_extra_policy="season00",
            do_rename=True,
            do_move=True,
            target_dir=None,
            adapter_override=_DummyAdapter(),
        )
        assert res_std["summary"]["move"] == len(_SAMPLE_FILES)
        assert res_std["summary"]["conflict"] == 0
        for it in res_std["items"]:
            assert "/电视剧/综艺/" not in it["dst_path"]
            assert it["dst_path"].startswith("/影视/综艺/现在就出发 (2023)/Season 0")

        # 场景 3：改名 + 自定义 target_dir=/影视/综艺/现在就出发 (2023) —— 自动生成 Season 04 子目录不再平铺！
        res_custom = repair_svc.preview_library_repair(
            db,
            root="/影视/综艺",
            scope="/影视/综艺/现在就出发",
            include_variety=True,
            variety_mode="date_seq",
            variety_extra_policy="same_season",
            do_rename=True,
            do_move=True,
            target_dir="/影视/综艺/现在就出发 (2023)",
            adapter_override=_DummyAdapter(),
        )
        assert res_custom["summary"]["move"] == len(_SAMPLE_FILES)
        assert all(
            it["dst_path"].startswith("/影视/综艺/现在就出发 (2023)/Season 04/现在就出发.S04E")
            for it in res_custom["items"]
        )
