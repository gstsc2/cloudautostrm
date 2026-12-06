"""Item 23 专项回归测试：防和谐混淆命名还原、MMDD期综艺期号、追剧单壳自动脱壳与子目录 TMDB 重命名及预览提示。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
import app.models  # noqa: F401
from app.extensions.runtime import guessit_fallback
from app.extensions.runtime.drama_executor import DramaTaskExecutor
from app.extensions.runtime.execution_log import ExecutionLog
from app.schemas.task_browse import SharePreviewIn
from app.services import task_share_preview
from app.services.monitor_organize import identify, identify_normalizers


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with Session() as db:
        yield db
    engine.dispose()


# =====================================================================
# 1. 防和谐插符清洗、安全拆字还原与括号外壳挽救
# =====================================================================


def test_clean_anti_censorship_text_and_false_positive_guard():
    # 命中汉字间 !@#$%^&* 信号：洗符 + 按安全拆字表还原合体字
    cleaned, obf = identify_normalizers.clean_anti_censorship_text("后!@会!#友!&其月")
    assert obf is True
    assert cleaned == "后会友期"

    cleaned2, obf2 = identify_normalizers.clean_anti_censorship_text("木!子.弓#长.古$月")
    assert obf2 is True
    assert "李" in cleaned2 and "张" in cleaned2 and "胡" in cleaned2

    # 正常片名绝不触发拆字误伤，也不误剥单符号
    for normal in ("日月潭.2024.1080p.mp4", "女子学院.S01E01.mp4", "木子李.2023.mkv", "先导片-后会友期.4K.mp4"):
        out, hit = identify_normalizers.clean_anti_censorship_text(normal)
        assert hit is False
        assert out == normal


def test_identify_anticensorship_bracketed_and_unbracketed(db_session):
    # 1) 括号外壳目录 + 第1期.mp4
    assert identify.work_title_from_parent("H【后!@会!#友!&其月】") == "后会友期"
    assert identify.work_title_from_parent("综艺/H【后!@会!#友!&其月】/Season 01") == "后会友期"
    assert identify.work_title_from_parent("后!@会!#友!&其月") == "后会友期"
    assert identify.parse_dir_title("H【后!@会!#友!&其月】") == "后会友期"

    res1 = identify.identify_file(
        db_session,
        file_name="H【后!@会!#友!&其月】/第1期.mp4",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert res1.title == "后会友期"
    assert res1.media_type == "tv"
    assert res1.is_variety is True
    assert res1.period_no == 1
    assert res1.episode == 1
    assert res1.needs_confirm is False

    # 2) 无括号防和谐文件名：后!@会!#友!&其月.20261204.4K.mp4
    res2 = identify.identify_file(
        db_session,
        file_name="后!@会!#友!&其月.20261204.4K.mp4",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert res2.title == "后会友期"
    assert res2.media_type == "tv"
    assert res2.is_variety is True
    assert res2.date_period == 20261204
    assert res2.period_no == 20261204
    assert res2.screen_size == "4K"

    # 3) 正常片名与多括号动漫字幕组不被误伤
    p_sunmoon = identify.parse_media_name("日月潭.2024.1080p.mp4")
    assert p_sunmoon.title == "日月潭"
    p_anime = identify.parse_media_name("【幻樱字幕组】【进击的巨人】【第04集】【1080P】.mp4")
    assert p_anime.title == "进击的巨人"
    assert p_anime.episode == 4


# =====================================================================
# 2. 4 位无分隔 MMDD期 综艺期号解析
# =====================================================================


def test_mmdd_period_parsing_and_exclusions(db_session):
    # 1) 纯 1204期.mp4（配合括号混淆父目录）
    res = identify.identify_file(
        db_session,
        file_name="1204期.mp4",
        parent_dir="H【后!@会!#友!&其月】",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert res.title == "后会友期"
    assert res.media_type == "tv"
    assert res.is_variety is True
    assert res.date_period == 1204
    assert res.period_no is None
    assert res.episode is None

    # 2) 第0315期 & 片名+1204期 剥离期号残渣
    p_prefix = identify.parse_media_name("第0315期.mp4", parent_dir="综艺/后会友期")
    assert p_prefix.is_variety is True
    assert p_prefix.date_period == 315
    assert p_prefix.episode is None

    p_inline = identify.parse_media_name("后会友期.1204期.4K.mp4")
    assert p_inline.title == "后会友期"
    assert p_inline.date_period == 1204
    assert p_inline.screen_size == "4K"

    # 3) 排除 19xx/20xx 年份、8 位日期、非法历法日期（0230/0431）
    p_yr = identify.parse_media_name("2026期.mp4", parent_dir="综艺/后会友期")
    assert p_yr.date_period is None
    p_1999 = identify.parse_media_name("1999期.mp4", parent_dir="综艺/后会友期")
    assert p_1999.date_period is None
    p_bad_feb = identify.parse_media_name("0230期.mp4", parent_dir="综艺/后会友期")
    assert p_bad_feb.date_period is None
    p_8d = identify.parse_media_name("20261204期.mp4", parent_dir="综艺/后会友期")
    assert p_8d.date_period == 20261204
    assert p_8d.period_no == 20261204

    # 4) guessit_fallback: _RE_VARIETY_PERIOD_MMDD 优先于 _RE_CN_PERIOD，不把 1204期 错拆为 period_no=4
    sig = guessit_fallback.parse_variety_signals("1204期.mp4")
    assert sig["short_mmdd"] == (12, 4)
    assert sig["period_no"] is None

    seasons_full = [
        {
            "season_number": 1,
            "episodes": [
                {"episode_number": 1, "air_date": "2026-11-06", "name": "第1期"},
                {"episode_number": 5, "air_date": "2026-12-04", "name": "第5期"},
            ],
        }
    ]
    target = guessit_fallback.guessit_media_target(
        "1204期.mp4",
        media_type="tv",
        tmdb_title="后会友期",
        tv_seasons_full=seasons_full,
    )
    assert target == "后会友期.S01E05.mp4"

    # 无 seasons_full 且非 slot 模式时，不把 1204 幻觉拼成 S01E1204
    assert (
        guessit_fallback.guessit_media_target(
            "1204期.mp4",
            media_type="tv",
            tmdb_title="后会友期",
        )
        is None
    )


# =====================================================================
# 3. 追剧单壳自动脱壳、子目录 TMDB 重命名与分享预览提示
# =====================================================================


def test_should_unwrap_single_wrapper_dir_matrix():
    fn = identify_normalizers.should_unwrap_single_wrapper_dir
    # 防和谐混淆单壳：即便 savepath 是通用转存根也脱壳
    assert fn("H【后!@会!#友!&其月】", savepath="/转存目录") is True
    assert fn("后!@会!#友!&其月", savepath="/转存目录") is True
    # 普通片名壳在通用目录下不脱壳；在具体作品目录下脱壳
    assert fn("三体.2023.4K", savepath="/转存目录") is False
    assert fn("三体.2023.4K", savepath="/in") is False
    assert fn("后会友期.4K合集", savepath="/媒体库/综艺/后会友期") is True
    # 标准季/结构目录永不脱壳
    for structural in ("Season 01", "Season 1", "S01", "第1季", "第 1 季 - 2160p WEB-DL", "Specials", "SP"):
        assert fn(structural, savepath="/媒体库/剧集/庆余年") is False


class _FakeUnwrapQuarkAdapter:
    DRIVE_TYPE = "quark"
    is_active = True
    nickname = "test-quark"

    def __init__(self, *, root_items: list[dict], subdir_items: dict[str, list[dict]], existing_paths: dict[str, str] | None = None):
        self.root_items = root_items
        self.subdir_items = subdir_items
        self.existing_paths = dict(existing_paths or {})
        self.savepath_fid = {"/": "0", **self.existing_paths}
        self.mkdir_calls: list[str] = []
        self.saved_calls: list[tuple[str, list[str]]] = []
        self.rename_calls: list[tuple[str, str]] = []
        self._seq = 0

    def init(self):
        return True

    def extract_url(self, url):
        return "pwd_item23", "", "0", None

    def get_stoken(self, pwd_id, passcode=""):
        return {"status": 200, "data": {"stoken": "st-ok"}}

    def get_detail(self, pwd_id, stoken, pdir_fid="0"):
        key = str(pdir_fid or "0")
        if key in ("0", ""):
            return {"status": 200, "data": {"list": list(self.root_items)}}
        return {"status": 200, "data": {"list": list(self.subdir_items.get(key, []))}}

    def get_fids(self, paths):
        out = []
        for p in paths:
            norm = "/" + str(p or "").strip("/")
            fid = self.existing_paths.get(norm)
            if fid:
                out.append({"file_path": p, "fid": fid})
        return out

    def mkdir(self, savepath):
        norm = "/" + str(savepath or "").strip("/")
        assert not str(savepath).endswith("/") or str(savepath) == "/", f"unexpected trailing slash in mkdir({savepath!r})"
        self.mkdir_calls.append(norm)
        self._seq += 1
        fid = f"dir-fid-{self._seq}"
        self.existing_paths[norm] = fid
        return {"code": 0, "status": 200, "data": {"fid": fid}}

    def ls_dir(self, fid, **kwargs):
        return {"status": 200, "data": {"list": []}}

    def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=None):
        self.saved_calls.append((str(to_pdir_fid), list(fid_list)))
        return {
            "code": 0,
            "status": 200,
            "data": {"_sync": True, "save_as_top_fids": [f"saved-{fid}" for fid in fid_list]},
        }

    def rename(self, fid, new_name):
        self.rename_calls.append((str(fid), str(new_name)))
        return {"code": 0, "status": 200}


def test_drama_executor_unwraps_single_wrapper_and_renames_subdir_files():
    adapter = _FakeUnwrapQuarkAdapter(
        root_items=[
            {"fid": "ad_txt", "file_name": "入群防走丢.txt", "share_fid_token": "tad", "dir": False},
            {"fid": "wrap_dir", "file_name": "H【后!@会!#友!&其月】", "dir": True},
        ],
        subdir_items={
            "wrap_dir": [
                {"fid": "v1", "file_name": "第1期.mp4", "share_fid_token": "t1", "dir": False, "size": 500_000_000},
                {"fid": "v2", "file_name": "1204期.mp4", "share_fid_token": "t2", "dir": False, "size": 500_000_000},
            ]
        },
    )
    seasons_full = [
        {
            "season_number": 1,
            "episodes": [
                {"episode_number": 1, "air_date": "2026-11-06", "name": "第1期"},
                {"episode_number": 5, "air_date": "2026-12-04", "name": "第5期"},
            ],
        }
    ]
    log = ExecutionLog()
    exe = DramaTaskExecutor(
        adapter=adapter,
        task_data={
            "task_type": "drama",
            "taskname": "后会友期",
            "shareurl": "https://pan.quark.cn/s/pwd_item23",
            "savepath": "/媒体库/综艺/后会友期",
            "tmdb_id": 999001,
            "tmdb_media_type": "tv",
            "tmdb_series_title": "后会友期",
            "tmdb_tv_seasons": [{"season_number": 1, "episode_count": 10}],
            "tmdb_tv_seasons_full": seasons_full,
            "schedule_prechecked": True,
        },
        log=log,
    )
    tree = exe.execute()

    # 1) 只创建 savepath 本身，绝不套娃创建 H【后!@会!#友!&其月】 子目录
    assert adapter.mkdir_calls == ["/媒体库/综艺/后会友期"]
    assert all("H【" not in p for p in adapter.mkdir_calls)
    dest_fid = adapter.existing_paths["/媒体库/综艺/后会友期"]
    # natsorted 按文件名排序: "1204期.mp4" (v2) 在 "第1期.mp4" (v1) 之前
    assert adapter.saved_calls == [(dest_fid, ["v2"]), (dest_fid, ["v1"])]

    # 2) 子目录内文件同步执行 TMDB 重命名，且 history 记录 target_name
    assert ("saved-v1", "后会友期.S01E01.mp4") in adapter.rename_calls
    assert ("saved-v2", "后会友期.S01E05.mp4") in adapter.rename_calls
    targets = {e["target_name"] for e in exe.saved_history_entries}
    assert targets == {"后会友期.S01E01.mp4", "后会友期.S01E05.mp4"}
    assert getattr(tree, "_changed_relative_dirs") == [""]
    assert "脱壳" in log.render()


def test_drama_executor_preserves_season01_and_multidir_and_renames_inside():
    # A) 单 Season 01 目录不脱壳，但在 Season 01 内执行 TMDB 重命名
    ad_season = _FakeUnwrapQuarkAdapter(
        root_items=[{"fid": "s01", "file_name": "Season 01", "dir": True}],
        subdir_items={
            "s01": [
                {"fid": "ep1", "file_name": "第1期.mp4", "share_fid_token": "t1", "dir": False, "size": 500_000_000},
            ]
        },
    )
    exe_season = DramaTaskExecutor(
        adapter=ad_season,
        task_data={
            "task_type": "drama",
            "taskname": "后会友期",
            "shareurl": "https://pan.quark.cn/s/pwd_item23",
            "savepath": "/媒体库/综艺/后会友期",
            "tmdb_media_type": "tv",
            "tmdb_series_title": "后会友期",
            "schedule_prechecked": True,
        },
    )
    exe_season.execute()
    assert ad_season.mkdir_calls == ["/媒体库/综艺/后会友期/Season 01"]
    assert ("saved-ep1", "后会友期.S01E01.mp4") in ad_season.rename_calls

    # B) 多子目录不脱壳，保留各自子目录结构
    ad_multi = _FakeUnwrapQuarkAdapter(
        root_items=[
            {"fid": "d1", "file_name": "正片", "dir": True},
            {"fid": "d2", "file_name": "番外", "dir": True},
        ],
        subdir_items={
            "d1": [{"fid": "f1", "file_name": "第1集.mp4", "share_fid_token": "t1", "dir": False}],
            "d2": [{"fid": "f2", "file_name": "第2集.mp4", "share_fid_token": "t2", "dir": False}],
        },
    )
    exe_multi = DramaTaskExecutor(
        adapter=ad_multi,
        task_data={
            "task_type": "drama",
            "taskname": "庆余年",
            "shareurl": "https://pan.quark.cn/s/pwd_item23",
            "savepath": "/媒体库/剧集/庆余年",
            "tmdb_media_type": "tv",
            "tmdb_series_title": "庆余年",
            "schedule_prechecked": True,
        },
    )
    exe_multi.execute()
    assert "/媒体库/剧集/庆余年/正片" in ad_multi.mkdir_calls
    assert "/媒体库/剧集/庆余年/番外" in ad_multi.mkdir_calls
    assert ("saved-f1", "庆余年.S01E01.mp4") in ad_multi.rename_calls
    assert ("saved-f2", "庆余年.S01E02.mp4") in ad_multi.rename_calls


def test_task_share_preview_auto_unwrap_and_recurse_labels(db_session, monkeypatch):
    class _PreviewAdapter:
        def __init__(self, items):
            self._items = items

        def extract_url(self, url):
            return "pwd_prev", "", "0", None

        def get_stoken(self, pwd_id, passcode=""):
            return {"status": 200, "data": {"stoken": "st-ok"}}

        def get_detail(self, pwd_id, stoken, pdir_fid=""):
            return {"status": 200, "data": {"list": list(self._items)}}

    class _FakeManager:
        def __init__(self, items):
            self._items = items

        def get_adapter_for_task(self, *_a, **_kw):
            return _PreviewAdapter(self._items)

    monkeypatch.setattr(task_share_preview, "pick_default_account_name", lambda *_a, **_kw: "quark-default")
    monkeypatch.setattr(task_share_preview, "_load_dest_savepath_files", lambda *_a, **_kw: ([], []))

    # 1) 单壳防和谐目录 -> 标注「将自动递归转存（脱壳）」
    items_unwrap = [
        {"fid": "d1", "file_name": "H【后!@会!#友!&其月】", "dir": True},
        {"fid": "ad", "file_name": "加群.txt", "dir": False},
    ]
    monkeypatch.setattr(task_share_preview, "DatabaseAccountManager", lambda *_a, **_kw: _FakeManager(items_unwrap))
    out_unwrap = task_share_preview.preview_share_link(
        SharePreviewIn(shareurl="https://pan.quark.cn/s/pwd_prev", savepath="/转存目录"),
        db_session,
    )
    dir_item = next(it for it in out_unwrap.items if it.is_dir)
    assert dir_item.file_name_saved == "将自动递归转存（脱壳）"
    assert dir_item.file_name_re == "H【后!@会!#友!&其月】"

    # 2) Season 01 或多目录 -> 标注「将自动递归转存」
    items_season = [{"fid": "s1", "file_name": "Season 01", "dir": True}]
    monkeypatch.setattr(task_share_preview, "DatabaseAccountManager", lambda *_a, **_kw: _FakeManager(items_season))
    out_season = task_share_preview.preview_share_link(
        SharePreviewIn(shareurl="https://pan.quark.cn/s/pwd_prev", savepath="/媒体库/综艺/后会友期"),
        db_session,
    )
    assert out_season.items[0].file_name_saved == "将自动递归转存"

    # 3) 根目录已有视频且未启用 update_subdir -> 仍标注「未启用目录转存」
    items_mixed = [
        {"fid": "v1", "file_name": "第1期.mp4", "dir": False},
        {"fid": "d1", "file_name": "花絮", "dir": True},
    ]
    monkeypatch.setattr(task_share_preview, "DatabaseAccountManager", lambda *_a, **_kw: _FakeManager(items_mixed))
    out_mixed = task_share_preview.preview_share_link(
        SharePreviewIn(shareurl="https://pan.quark.cn/s/pwd_prev", savepath="/媒体库/综艺/后会友期"),
        db_session,
    )
    dir_mixed = next(it for it in out_mixed.items if it.is_dir)
    assert dir_mixed.file_name_saved == "未启用目录转存"
