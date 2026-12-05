"""v2.25.2 单测：存量库重编号、综艺模板占位符、任务级集号策略。"""

from __future__ import annotations

from app.services.monitor_organize import naming
from app.services.monitor_organize.renumber import _plan_dir, _period_of, _variant_of  # noqa: PLC2701


def _f(fid: str, name: str) -> dict:
    return {"fid": fid, "name": name}


def test_plan_dir_orders_part_and_variant_and_keeps_tail():
    files = [
        _f("a", "后会友期.S01E03.下.沉浸版.mp4"),
        _f("b", "后会友期.S01E03.上.mp4"),
        _f("c", "后会友期.S01E03.上.沉浸版.mp4"),
        _f("d", "后会友期.S01E03.下.mp4"),
    ]
    plan = {row["fid"]: row["new"] for row in _plan_dir(files)}
    # 上正片 → 上沉浸 → 下正片 → 下沉浸（后缀原样保留）
    assert plan["b"] == "后会友期.S01E01.上.mp4"
    assert plan["c"] == "后会友期.S01E02.上.沉浸版.mp4"
    assert plan["d"] == "后会友期.S01E03.下.mp4"
    assert plan["a"] == "后会友期.S01E04.下.沉浸版.mp4"


def test_plan_dir_is_idempotent():
    files = [_f("a", "剧.S01E01.mp4"), _f("b", "剧.S01E02.mp4")]
    plan = _plan_dir(files)
    assert all(row["changed"] is False for row in plan)


def test_plan_dir_skips_non_episode_files():
    files = [_f("a", "sample_clip.mp4"), _f("n", "readme.txt"), _f("b", "剧.S01E01.mkv"), _f("c", "剧.S01E02.mkv")]
    plan = {row["fid"]: row for row in _plan_dir(files)}
    assert "a" not in plan  # 既无 SxxExx 又无综艺信号的普通文件不参与
    assert "n" not in plan
    assert plan["b"]["new"] == "剧.S01E01.mkv"
    assert plan["c"]["new"] == "剧.S01E02.mkv"


def test_period_and_variant_parsing():
    assert _period_of("第3期上：话需讲清楚.mp4") == 3
    assert _period_of("11.26上.mp4") == 1126
    assert _variant_of("剧.第3期.沉浸版.mp4") == "沉浸版"
    assert _variant_of("剧.第3期.mp4") == ""
    assert _variant_of("剧.S01E01.上.mp4") == ""


def test_template_values_have_period_and_variant():
    string_values, int_values = naming.build_template_values(
        title="后会友期", season=1, episode=2, period=3, part="上", variant="沉浸版", ext=".mp4"
    )
    assert string_values["period"] == "03"
    assert string_values["period_num"] == "3"
    assert string_values["part"] == "上"
    assert string_values["variant"] == "沉浸版"
    assert string_values["variant_suffix"] == ".沉浸版"
    assert int_values["period"] == 3

    plan = naming.build_name_plan(
        media_type="tv",
        title="后会友期",
        season=1,
        episode=2,
        ext=".mp4",
        templates=naming.NamingTemplates(tv_file="{title}.S{season}E{episode}.P{period}{variant_suffix}{ext}"),
        period_no=3,
        variant="沉浸版",
    )
    assert plan.file_name == "后会友期.S01E02.P03.沉浸版.mp4"


def test_variety_episode_mode_per_file_keys_are_distinct():
    from app.services.monitor_organize.episode_seq import (
        VARIETY_EPISODE_MODE_PER_FILE,
        VARIETY_EPISODE_MODE_PER_PERIOD,
        build_episode_key,
    )

    state = {
        "period_no": 3,
        "date_period": None,
        "episode": 3,
        "part": "上",
        "version": "沉浸版",
    }

    per_period = build_episode_key(state, mode=VARIETY_EPISODE_MODE_PER_PERIOD)
    per_file = build_episode_key(state, mode=VARIETY_EPISODE_MODE_PER_FILE)
    assert per_period and per_file
    assert per_file.startswith("p3:")


def test_renumber_plan_is_idempotent_on_normalized_library():
    """v2.25.3：已按「每文件一集」规整过的库再跑一次必须 0 变更（否则会洗乱集号）。"""
    from app.services.monitor_organize.renumber import _plan_dir

    names = [
        "后会友期.S01E01.mp4",
        "后会友期.S01E02.沉浸版.mp4",
        "后会友期.S01E03.上.mp4",
        "后会友期.S01E04.上.沉浸版.mp4",
        "后会友期.S01E05.下.mp4",
        "后会友期.S01E06.下.沉浸版.mp4",
        "后会友期.S01E07.抢鲜版.mp4",
        "后会友期.S01E08.加更版.mp4",
    ]
    plan = _plan_dir([{"fid": f"f{i}", "name": n} for i, n in enumerate(names)])
    assert [r["changed"] for r in plan] == [False] * len(names)


def test_renumber_plan_splits_duplicate_episode_and_orders_parts_first():
    """v2.25.3：同一集号的多版本要裂成多个集号，且 上/下 排在「整期」之前、抢鲜排最后。"""
    from app.services.monitor_organize.renumber import _plan_dir

    names = ["x.S01E01.mp4", "x.S01E01.上.mp4", "x.S01E01.上.沉浸版.mp4", "x.S01E01.下.mp4", "x.S01E01.抢鲜版.mp4"]
    plan = {r["old"]: r["new"] for r in _plan_dir([{"fid": f"d{i}", "name": n} for i, n in enumerate(names)])}
    assert plan["x.S01E01.上.mp4"] == "x.S01E01.上.mp4"
    assert plan["x.S01E01.上.沉浸版.mp4"] == "x.S01E02.上.沉浸版.mp4"
    assert plan["x.S01E01.下.mp4"] == "x.S01E03.下.mp4"
    assert plan["x.S01E01.mp4"] == "x.S01E04.mp4"
    assert plan["x.S01E01.抢鲜版.mp4"] == "x.S01E05.抢鲜版.mp4"
    assert len(set(plan.values())) == len(plan)


def test_renumber_plan_orders_by_period_when_name_has_period():
    """v2.25.3：文件名带「第N期」时按期号优先排序（期号 > 上/下 > 版本）。"""
    from app.services.monitor_organize.renumber import _plan_dir

    names = [
        "秀 第2期.S01E05.mp4",
        "秀 第1期.S01E02.沉浸版.mp4",
        "秀 第1期.S01E01.mp4",
        "秀 第2期.S01E04.上.mp4",
    ]
    plan = {r["old"]: r["new"] for r in _plan_dir([{"fid": f"p{i}", "name": n} for i, n in enumerate(names)])}
    assert plan["秀 第1期.S01E01.mp4"] == "秀 第1期.S01E01.mp4"
    assert plan["秀 第1期.S01E02.沉浸版.mp4"] == "秀 第1期.S01E02.沉浸版.mp4"
    assert plan["秀 第2期.S01E04.上.mp4"] == "秀 第2期.S01E03.上.mp4"
    assert plan["秀 第2期.S01E05.mp4"] == "秀 第2期.S01E04.mp4"


def test_r2_155_db_busy_response_detection():
    """R2-155：只有 503 + DB_BUSY 才算「瞬时写锁」，其它 5xx 仍要判缺陷。"""
    from app.services.selfcheck.checks import _is_db_busy_response

    class _Resp:
        def __init__(self, code, text):
            self.status_code = code
            self.text = text

    assert _is_db_busy_response(_Resp(503, '{"code": "DB_BUSY", "message": "数据库繁忙"}')) is True
    assert _is_db_busy_response(_Resp(503, '{"code": "DB_BUSY", "detail": "database is locked"}')) is True
    assert _is_db_busy_response(_Resp(500, '{"code": "DB_BUSY"}')) is False
    assert _is_db_busy_response(_Resp(503, "<html>502 Bad Gateway</html>")) is False
    assert _is_db_busy_response(_Resp(200, '{"code": "DB_BUSY"}')) is False
