"""追剧任务压缩包识别与原生云解压（zip / rar / 7z）回归测试。"""

from __future__ import annotations

from treelib import Tree

from app.extensions.plugins.auto_unarchive import Auto_unarchive
from app.extensions.runtime.drama_executor import DramaTaskExecutor
from app.extensions.runtime.magic_rename import MagicRename
from app.services.task_share_preview import _TmdbPreviewMeta, _evaluate_preview_item


def test_drama_plan_recognizes_archives_when_auto_unarchive_enabled():
    share_files = [
        {"fid": "f1", "fid_token": "t1", "file_name": "庆余年.S02E01.zip", "size": 2_000_000_000},
        {"fid": "f2", "fid_token": "t2", "file_name": "庆余年.S02E02.rar", "size": 2_000_000_000},
        {"fid": "f3", "fid_token": "t3", "file_name": "庆余年.S02E03.7z", "size": 2_000_000_000},
        {"fid": "f4", "fid_token": "t4", "file_name": "推广说明.txt", "size": 100},
    ]

    # 未开启自动解压：压缩包与文本均跳过
    ex_off = DramaTaskExecutor(
        adapter=object(),
        task_data={
            "taskname": "庆余年",
            "tmdb_series_title": "庆余年",
            "tmdb_media_type": "tv",
            "addition": {"auto_unarchive": {"enable": False}},
            "extra": {},
        },
    )
    assert ex_off._allow_archives_for_task() is False
    plan_off = ex_off._plan_transfer(share_files=share_files, dest_file_list=[])
    assert plan_off == []

    # 开启自动解压（即便绑定了 TMDB）：zip / rar / 7z 全部识别放行，txt 仍过滤
    ex_on = DramaTaskExecutor(
        adapter=object(),
        task_data={
            "taskname": "庆余年",
            "tmdb_series_title": "庆余年",
            "tmdb_media_type": "tv",
            "addition": {"auto_unarchive": {"enable": True, "auto_clean": True, "auto_clean_zipdir": True}},
            "extra": {},
        },
    )
    assert ex_on._allow_archives_for_task() is True
    plan_on = ex_on._plan_transfer(share_files=share_files, dest_file_list=[])
    assert len(plan_on) == 3
    assert [p.origin_name for p in plan_on] == [
        "庆余年.S02E01.zip",
        "庆余年.S02E02.rar",
        "庆余年.S02E03.7z",
    ]
    assert all(p.target_name.endswith(ext) for p, ext in zip(plan_on, (".zip", ".rar", ".7z")))


def test_share_preview_handles_zip_rar_7z_based_on_allow_archives():
    mr = MagicRename()
    mr.set_taskname("庆余年")
    tmdb_meta = _TmdbPreviewMeta(
        disable_guessit_fallback=False,
        tv_tpl="",
        movie_tpl="",
        tmdb_series_title="庆余年",
        tmdb_media_type="tv",
    )

    raw_rar = {"fid": "f1", "fid_token": "t1", "file_name": "庆余年.S02E05.rar", "size": 123456}
    ev_off = _evaluate_preview_item(
        raw_rar,
        mr=mr,
        pattern="",
        replace="",
        compiled_search=None,
        compiled_subdir=None,
        filter_only_mode=False,
        default_transfer_all_mode=False,
        ignore_ext=True,
        dir_filename_list=[],
        startfid="",
        start_ts=None,
        fid_keep=None,
        tmdb_meta=tmdb_meta,
        allow_archives=False,
    )
    assert ev_off is not None
    assert "压缩包" in str(ev_off.get("file_name_saved") or "")
    assert ev_off.get("file_name_re") is None

    ev_on = _evaluate_preview_item(
        raw_rar,
        mr=mr,
        pattern="",
        replace="",
        compiled_search=None,
        compiled_subdir=None,
        filter_only_mode=False,
        default_transfer_all_mode=False,
        ignore_ext=True,
        dir_filename_list=[],
        startfid="",
        start_ts=None,
        fid_keep=None,
        tmdb_meta=tmdb_meta,
        allow_archives=True,
    )
    assert ev_on is not None
    assert ev_on.get("file_name_saved") is None
    assert str(ev_on.get("file_name_re") or "").endswith(".rar")


def test_auto_unarchive_root_and_subdir_and_unsupported_drive():
    class FakeQuark:
        DRIVE_TYPE = "quark"
        savepath_fid = {"/转存/庆余年": "fid_root"}

        def __init__(self):
            self.unarchive_calls = []
            self.renamed = []
            self.moved = []
            self.deleted = []

        def unarchive(self, fid, to_pdir_fid):
            self.unarchive_calls.append((fid, to_pdir_fid))
            return {"code": 0, "data": {"task_id": f"task_{fid}"}}

        def query_task(self, task_id):
            if task_id == "task_zip1":
                return {"code": 0, "data": {"unarchive_result": {"list": [{"fid": "dir_zip1", "file_name": "庆余年.S02E01", "dir": True}]}}}
            return {"code": 0, "data": {"unarchive_result": {"list": [{"fid": "dir_zip2", "file_name": "raw_02", "dir": True}]}}}

        def ls_dir(self, fid):
            if fid == "dir_zip1":
                return {"code": 0, "data": {"list": [{"fid": "vid1", "file_name": "inner.mkv", "dir": False}]}}
            return {"code": 0, "data": {"list": [{"fid": "vid2", "file_name": "庆余年.S02E02.2160p.mp4", "dir": False}]}}

        def rename(self, fid, new_name):
            self.renamed.append((fid, new_name))
            return {"code": 0}

        def move_files(self, fids, to_pdir_fid):
            self.moved.append((list(fids), to_pdir_fid))
            return {"code": 0}

        def delete(self, fids):
            self.deleted.extend(fids)
            return True

    tree = Tree()
    tree.create_node("庆余年", "root")
    tree.create_node(
        "1. 庆余年.S02E01.zip -> 庆余年.S02E01.zip",
        "item-1",
        parent="root",
        data={"fid": "zip1", "pdir_fid": "fid_root", "file_name": "庆余年.S02E01.zip", "file_name_re": "庆余年.S02E01.zip", "is_dir": False, "relative_dir": ""},
    )
    tree.create_node(
        "raw_02.7z -> raw_02.7z",
        "item-2",
        parent="root",
        data={"fid": "zip2", "pdir_fid": "fid_s02", "file_name": "raw_02.7z", "file_name_re": "raw_02.7z", "is_dir": False, "relative_dir": "Season 02"},
    )

    acc = FakeQuark()
    logs: list[str] = []
    task_data = {
        "taskname": "庆余年",
        "savepath": "/转存/庆余年",
        "tmdb_series_title": "庆余年",
        "tmdb_media_type": "tv",
        "addition": {"auto_unarchive": {"enable": True, "auto_clean": True, "auto_clean_zipdir": True}},
        "extra": {},
    }
    ua = Auto_unarchive(global_enable=False, max_concurrent=3)
    ua.run(task_data, account=acc, tree=tree, emit_line=logs.append)

    # 根目录与子目录各自解压并移动回自己的 pdir_fid
    assert acc.unarchive_calls == [("zip1", "fid_root"), ("zip2", "fid_s02")]
    assert (["vid1"], "fid_root") in acc.moved
    assert (["vid2"], "fid_s02") in acc.moved
    assert set(acc.deleted) == {"zip1", "dir_zip1", "zip2", "dir_zip2"}
    assert "Season 02" in getattr(tree, "_changed_relative_dirs", [])

    # 幂等防重跑
    ua.run(task_data, account=acc, tree=tree, emit_line=logs.append)
    assert len(acc.unarchive_calls) == 2

    # 不支持的网盘必须明确提示且不删原包
    class Fake115:
        DRIVE_TYPE = "115"
        savepath_fid = {"/转存/庆余年": "fid_root"}

    logs_115: list[str] = []
    task_115 = {
        "taskname": "庆余年",
        "savepath": "/转存/庆余年",
        "addition": {"auto_unarchive": {"enable": True}},
        "extra": {},
    }
    ua.run(task_115, account=Fake115(), tree=tree, emit_line=logs_115.append)
    assert any("暂不支持云端在线解压" in line for line in logs_115)
