"""v2.19.0 全阶段（A ~ G，25 条）专项回归与验收测试。"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
from unittest.mock import MagicMock, patch
import zipfile

from fastapi.testclient import TestClient
import pytest

from app.api.routes.tasks import _merge_shareurl_passcode
from app.core.error_catalog import export_catalog
from app.core.errors import ApiError
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.baidu_adapter import BaiduAdapter
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.task import Task
from app.services import (
    backup_restore,
    credentials_health,
    dl2_redirect,
    dl302_settings,
    dl302_strm,
    drama_share_autoupdate,
    drive_account_lsdir_cache,
    drive_accounts,
    library_episode_dedup,
    task_transfer_plan,
    tasks as task_service,
)
from app.services.monitor_organize import applier
from app.services.notifications.sender import find_unknown_template_vars
from app.services.selfcheck import checks as sc_checks


# ==================== Stage A: R2-106 / R2-125 / R2-108 ====================


def test_stage_a_r2106_fullwidth_part_and_r2108_media_whitelist():
    # R2-106
    s_src = library_episode_dedup.extract_episode_signature("第4期（上）.mp4")
    s_lib = library_episode_dedup.extract_episode_signature("后会友期.S01E04.上.mp4")
    assert set(s_src["keys"]) & set(s_lib["keys"])
    s_pian = library_episode_dedup.extract_episode_signature("第4期（上篇）.mp4")
    assert s_pian["part"] == "上"

    # R2-108 白名单：视频+字幕保留，压缩包/文档/图片/无扩展名说明一律过滤
    for ok_file in ("movie.mkv", "ep01.mp4", "ep01.srt", "ep01.ass"):
        assert library_episode_dedup.is_transfer_junk(ok_file) is False
    for junk_file in ("pack.zip", "part1.rar", "README.md", "README", "cover.jpg", "guide.pdf", "note.txt"):
        assert library_episode_dedup.is_transfer_junk(junk_file) is True
    assert library_episode_dedup.is_transfer_junk("pack.zip", allow_archives=True) is False


def test_stage_a_r2125_movie_three_tier_dedup(db_session, tmp_path):
    # Tier 1: 本地 .nfo 含 <tmdbid>693134</tmdbid>
    movie_dir = tmp_path / "电影" / "沙丘2 (2024)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "沙丘2 (2024).strm").write_text("http://127.0.0.1:5115/dl/quark/a.mkv", encoding="utf-8")
    (movie_dir / "movie.nfo").write_text(
        "<movie><title>沙丘2</title><year>2024</year><tmdbid>693134</tmdbid></movie>",
        encoding="utf-8",
    )

    acc = DriveAccount(
        name="夸克测试A",
        drive_type="quark",
        cookie="k=v",
        config_json=json.dumps({"cookie": "k=v", "lsdir_cache_path": "/媒体库"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="dir1",
            fid="f_dune",
            full_path="/媒体库/电影/沙丘2 (2024)/沙丘2.2024.2160p.mkv",
            name="沙丘2.2024.2160p.mkv",
            is_dir=False,
            size=18_530_000_000,
        )
    )
    db_session.commit()

    # T1: .nfo tmdbid 命中
    keys_t1 = library_episode_dedup.collect_library_existing_episodes(
        db_session,
        account_name="夸克测试A",
        taskname="沙丘2",
        tmdb_id=693134,
        media_type="movie",
        strm_root_dirs=[str(tmp_path)],
    )
    skip_t1, reason_t1 = library_episode_dedup.should_skip_by_episode_dedup(
        "Dune.Part.Two.2024.2160p.WEB-DL.mkv",
        existing_keys=keys_t1,
        file_size=19_900_000_000,
        task_tmdb_id=693134,
        media_type="movie",
        taskname="沙丘2",
    )
    assert skip_t1 is True
    assert "T1" in (reason_t1 or "")

    # T2: 无 tmdbid 时退化到 标题+年份
    keys_t2 = library_episode_dedup.collect_library_existing_episodes(
        db_session,
        account_name="夸克测试A",
        taskname="沙丘2",
        tmdb_id=None,
        media_type="movie",
        strm_root_dirs=[],
    )
    skip_t2, reason_t2 = library_episode_dedup.should_skip_by_episode_dedup(
        "沙丘2.2024.1080p.mkv",
        existing_keys=keys_t2,
        file_size=5_000_000_000,
        media_type="movie",
        taskname="沙丘2",
    )
    assert skip_t2 is True
    assert "T2" in (reason_t2 or "")

    # T3: 无 tmdbid 且无年份时退化到 大小 ±1%（18.53 GB vs 18.60 GB 误差 ~0.37%）
    skip_t3, reason_t3 = library_episode_dedup.should_skip_by_episode_dedup(
        "Dune.Part.Two.Remux.mkv",
        existing_keys=keys_t2,
        file_size=18_600_000_000,
        media_type="movie",
        taskname="沙丘2",
    )
    assert skip_t3 is True
    assert "T3" in (reason_t3 or "")

    # 护栏：同语种不同电影即便体积相近也不误杀
    skip_other, _ = library_episode_dedup.should_skip_by_episode_dedup(
        "阿凡达3.mkv",
        existing_keys=keys_t2,
        file_size=18_600_000_000,
        media_type="movie",
        taskname="阿凡达3",
    )
    assert skip_other is False


# ==================== Stage B: R2-128 ====================


def test_stage_b_r2128_base_adapter_supports_move_and_189_real_move():
    assert BaseCloudDriveAdapter.supports_move is False
    assert QuarkAdapter.supports_move is True
    assert Cloud189Adapter.supports_move is True
    assert Pan123Adapter.supports_move is True
    assert BaiduAdapter.supports_move is False
    assert AdapterFactory.supports_move("quark") is True
    assert AdapterFactory.supports_move("cloud189") is True
    assert AdapterFactory.supports_move("123pan") is True
    assert AdapterFactory.supports_move("baidu") is False

    baidu = BaiduAdapter(cookie="BDUSS=test", no_login=True)
    with pytest.raises(NotImplementedError):
        baidu.move_files(["fid1"], "dir1")

    # applier 遇到 supports_move=False 的适配器：先拦截为 unsupported，绝不原地 rename
    rename_called = []
    baidu.rename = lambda fid, name: rename_called.append((fid, name)) or {"code": 0}  # type: ignore[assignment]
    baidu.get_fids = lambda paths: [{"file_path": paths[0], "fid": "dir_target"}]  # type: ignore[assignment]
    baidu.ls_dir = lambda fid, max_items=0: {"code": 0, "data": {"list": []}}  # type: ignore[assignment]
    outcome = applier.execute_item(
        baidu,
        fid="f1",
        origin_name="orig.mkv",
        target_name="New (2024).mkv",
        rel_dir="Season 01",
        target_root="/媒体库",
        conflict_policy="skip",
        dry_run=False,
        no_new_dirs=False,
        dir_cache={},
        in_place=False,
    )
    assert outcome.status == "unsupported"
    assert "不支持移动" in (outcome.message or "")
    assert rename_called == []

    # Cloud189Adapter.move_files 复用 _open_batch_create_task("MOVE", ...) + 轮询 taskStatus==4
    c189 = Cloud189Adapter(cookie="ssoncookie=dummy", no_login=True)
    with (
        patch.object(c189, "_ensure_login", return_value=None),
        patch.object(c189, "_get_file_info", return_value={"fileId": "1001", "fileName": "ep1.mkv", "isFolder": False}),
        patch.object(c189, "_open_batch_create_task", return_value="batch-42") as m_create,
        patch.object(c189, "_open_batch_check_task", return_value={"taskStatus": 4}) as m_check,
    ):
        res = c189.move_files(["1001"], "folder_99")
    assert res["code"] == 0
    m_create.assert_called_once()
    assert m_create.call_args[0][0] == "MOVE"
    assert m_create.call_args[1]["target_folder_id"] == "folder_99"
    m_check.assert_called_once_with("MOVE", "batch-42")


def test_stage_b_r2128_create_organize_task_rejects_unsupported_drive(db_session):
    from app.api.routes.monitor_organize import _assert_source_supports_move

    acc_baidu = DriveAccount(
        name="百度测试号",
        drive_type="baidu",
        cookie="BDUSS=abc",
        config_json=json.dumps({"cookie": "BDUSS=abc"}),
        enabled=True,
    )
    db_session.add(acc_baidu)
    db_session.flush()
    src = MonitorSource(
        name="百度源",
        source_type="account",
        account_name="百度测试号",
        dir_path="/下载",
    )
    db_session.add(src)
    db_session.commit()

    with pytest.raises(ApiError) as ei:
        _assert_source_supports_move(db_session, src, "move")
    assert ei.value.code == "DRIVE_MOVE_UNSUPPORTED"
    # 原地改名（rename）仍放行
    _assert_source_supports_move(db_session, src, "rename")


# ==================== Stage C: R2-130 / F-110 ====================


def test_stage_c_r2130_diff_reclaim_and_f110_multi_roots(db_session, tmp_path):
    # F-110 死线①：父子重叠根目录直接拒绝
    with pytest.raises(ValueError, match="互相包含"):
        dl302_settings.validate_non_overlapping_sync_roots(["/媒体库", "/媒体库/电影"])

    # 非重叠多根目录合法
    roots = dl302_settings.validate_non_overlapping_sync_roots(["/媒体库", "/转存目录"])
    assert roots == ["/媒体库", "/转存目录"]

    acc = DriveAccount(
        name="夸克多根",
        drive_type="quark",
        cookie="k=v",
        config_json=json.dumps({"cookie": "k=v", "lsdir_cache_path": ["/媒体库", "/转存目录"]}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.flush()
    assert dl302_settings.extract_dl302_cache_base_paths(acc) == ["/媒体库", "/转存目录"]

    # R2-130: 模拟旧缓存里有已删除目录 /媒体库/tmp-del 及其孤儿深层文件（即便 dir 行缺失也能差集回收）
    db_session.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc.id, drive_type="quark", parent_fid="p0", fid="f_keep",
                full_path="/媒体库/电影/沙丘2.mkv", name="沙丘2.mkv", is_dir=False, size=1000,
            ),
            DriveAccountLsdirCache(
                account_id=acc.id, drive_type="quark", parent_fid="p_del", fid="f_del_1",
                full_path="/媒体库/tmp-del/ep01.mkv", name="ep01.mkv", is_dir=False, size=1000,
            ),
            DriveAccountLsdirCache(
                account_id=acc.id, drive_type="quark", parent_fid="p_del", fid="f_del_2",
                full_path="/媒体库/tmp-del/sub/ep02.mkv", name="ep02.mkv", is_dir=False, size=1000,
            ),
            DriveAccountLsdirCache(
                account_id=acc.id, drive_type="quark", parent_fid="p_stg", fid="f_stg",
                full_path="/转存目录/新剧.S01E01.mkv", name="新剧.S01E01.mkv", is_dir=False, size=1000,
            ),
        ]
    )
    db_session.commit()

    # 扫描 /媒体库，当前仅存在 电影 目录（tmp-del 已被删）
    drive_account_lsdir_cache.upsert_drive_account_lsdir_items(
        db_session,
        account_id=acc.id,
        drive_type="quark",
        parent_fid="p_root",
        parent_path="/媒体库",
        items=[{"fid": "d_movie", "file_name": "电影", "dir": True}],
    )
    db_session.commit()

    remaining_paths = {
        row.full_path
        for row in db_session.query(DriveAccountLsdirCache).filter_by(account_id=acc.id).all()
    }
    assert "/媒体库/tmp-del/ep01.mkv" not in remaining_paths
    assert "/媒体库/tmp-del/sub/ep02.mkv" not in remaining_paths
    assert "/媒体库/电影/沙丘2.mkv" in remaining_paths

    # F-110 死线②：/转存目录 默认 include_staging=False 时不生成 .strm
    cfg = {"strm_mode": "independent", "strm_layout": "flat"}
    tree_default, _, _ = dl302_strm.build_independent_strm_tree(
        db_session, [acc], "http://127.0.0.1:5115", cfg, include_staging=False
    )
    assert all("转存目录" not in k and "新剧" not in k for k in tree_default.keys())
    assert any("沙丘2" in k for k in tree_default.keys())

    # 显式 include_staging=True 时才纳入暂存目录
    tree_with_stg, _, _ = dl302_strm.build_independent_strm_tree(
        db_session, [acc], "http://127.0.0.1:5115", cfg, include_staging=True
    )
    assert any("新剧" in k for k in tree_with_stg.keys())

    # R2-130: 磁盘孤儿 .strm 在已有 manifest 且 full + prune_orphans=True 时被清理（pruned >= 2）
    manifest_path = tmp_path / f"{dl302_strm._MANIFEST_PREFIX}independent.json"
    manifest_path.write_text("[]", encoding="utf-8")
    dead1 = tmp_path / "tmp-del" / "ep01.strm"
    dead2 = tmp_path / "tmp-del" / "ep02.strm"
    dead1.parent.mkdir(parents=True)
    dead1.write_text("http://127.0.0.1:5115/dl/quark/a.mkv", encoding="utf-8")
    dead2.write_text("http://127.0.0.1:5115/dl/quark/b.mkv", encoding="utf-8")
    res_w = dl302_strm._write_strm_files(
        root_dir=str(tmp_path),
        mode="independent",
        tree=tree_default,
        prune_orphans=True,
        merge_manifest=False,
        dry_run=False,
    )
    assert res_w["removed_files"] >= 2
    assert not dead1.exists()
    assert not dead2.exists()


# ==================== Stage D: R2-126 / R2-129 ====================


def test_stage_d_r2126_passcode_merge_and_r2129_savepath_reset(db_session):
    assert _merge_shareurl_passcode("https://cloud.189.cn/t/abc", "1234") == "https://cloud.189.cn/t/abc?pwd=1234"
    assert _merge_shareurl_passcode("https://cloud.189.cn/t/abc?a=1", "1234") == "https://cloud.189.cn/t/abc?a=1&pwd=1234"
    # 已有 pwd 不重复拼接
    assert _merge_shareurl_passcode("https://cloud.189.cn/t/abc?pwd=9999", "1234") == "https://cloud.189.cn/t/abc?pwd=9999"

    # R2-129: PATCH 改 savepath 时清理真正的 transferred_history_json 列与 addition 旧残渣
    t = Task(
        task_uid="u-r2129",
        taskname="测试剧",
        task_type="drama",
        shareurl="https://pan.quark.cn/s/abcdef",
        savepath="/转存目录/r129a",
        transferred_history_json=json.dumps([{"origin_name": "E01.mkv", "target_name": "E01.mkv"}]),
        addition_json=json.dumps({"transferred_history": [{"origin_name": "E01.mkv", "target_name": "E01.mkv"}]}),
    )
    db_session.add(t)
    db_session.commit()

    updated = task_service.update_task(db_session, t.id, savepath="/转存目录/r129b")
    db_session.commit()
    assert updated.transferred_history_json is None
    add_after = json.loads(updated.addition_json or "{}")
    assert "transferred_history" not in add_after

    # R2-129 + F-110: /转存目录 暂存文件不计入「媒体库已有」判重源
    acc_stg = DriveAccount(
        name="天翼暂存测试",
        drive_type="cloud189",
        cookie="SSON=ok",
        config_json=json.dumps({"SSON": "ok", "lsdir_cache_path": ["/媒体库", "/转存目录"]}),
        enabled=True,
    )
    db_session.add(acc_stg)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_stg.id,
            drive_type="cloud189",
            parent_fid="p_stg",
            fid="f_r129a_1",
            full_path="/转存目录/r129a/父子刑警.S01E01.mkv",
            name="父子刑警.S01E01.mkv",
            is_dir=False,
            size=1024 * 1024 * 500,
        )
    )
    db_session.commit()
    keys_stg = library_episode_dedup.collect_library_existing_episodes(
        db_session,
        account_name="天翼暂存测试",
        taskname="父子刑警",
        media_type="tv",
    )
    assert ("se", "1", "1", "", "") not in keys_stg


# ==================== Stage E: R2-118 / F-093 / R2-121 / R2-122 / R2-127 / R2-131 ====================


def test_stage_e_static_split_template_warn_error_catalog_and_189_expired():
    # R2-118: static.f823 与 static.swallow message 不再互串
    f823_res = sc_checks.check_static_f823(remaining_s=30.0)
    assert f823_res["status"] == "pass"
    assert "F823_F821_STATIC_CHECK_OK" in f823_res["message"]
    assert "SWALLOW_BASELINE_OK" not in f823_res["message"]

    # F-093: 未知模板变量告警
    assert find_unknown_template_vars("任务 {task_name} 完成，未知 {foo_bar} 与 {baz}") == ["foo_bar", "baz"]
    assert find_unknown_template_vars("任务 {task_name} 成功 {count}") == []

    # R2-121: 零链接首次搜源拒绝 200 MiB 以下残缺占位源（v2.22 统一转 needs_manual 不自动采纳）
    ok_stub, reason_stub, _ = drama_share_autoupdate.evaluate_share_candidate_upgrade(
        {"files": 0, "bytes": 0, "season": None, "episode": None},
        {"files": 1, "bytes": 50 * 1024 * 1024, "season": 1, "episode": 10, "max_ep": "S01E10"},
        allow_downgrade=False,
    )
    assert ok_stub is False
    assert reason_stub == "needs_manual"

    # R2-122: 全仓 raise 的业务错误码均已登记进 error_catalog
    cat = export_catalog()["items"]
    pat = re.compile(
        r"(?:bad_request|not_found|conflict|forbidden|unauthorized|ApiError)\(\s*(?:code\s*=\s*)?['\"]([A-Z][A-Z0-9_]{2,})['\"]"
    )
    app_root = Path(__file__).resolve().parents[1] / "app"
    missing = set()
    for py_file in app_root.rglob("*.py"):
        for m in pat.finditer(py_file.read_text(encoding="utf-8", errors="ignore")):
            if m.group(1) not in cat:
                missing.add(m.group(1))
    assert not missing, f"未登记进 error_catalog 的错误码: {sorted(missing)}"

    # R2-127: 189 失效分享不报「提取码不能为空」
    c189 = Cloud189Adapter(cookie="ssoncookie=dummy", no_login=True)
    with patch.object(c189, "_get_share_info_by_code_v2", return_value={"shareMode": "1", "shareId": "", "fileId": ""}):
        res_exp = c189.get_stoken("expiredcode", "")
    assert res_exp["status"] == 404
    assert "失效" in res_exp["message"]
    assert "提取码不能为空" not in res_exp["message"]


# ==================== Stage F: 需求-032 S1 修订二 (/dl2/) + R2-133/R2-134 ====================


def test_stage_f_r2133_cloud189_code_zero_and_errorcode_zero():
    """R2-133: ls_dir 返回 code=0 且 getFileDownloadUrl 返回 errorCode='0' 时正常解析直链并返回 fid。"""
    c189 = Cloud189Adapter(cookie="ssoncookie=dummy", no_login=True)
    with (
        patch.object(c189, "_ensure_login", return_value=None),
        patch.object(
            c189,
            "ls_dir",
            side_effect=[
                {"code": 0, "message": "success", "data": {"list": [{"file_name": "媒体库", "fid": "d1", "dir": True}]}},
                {"code": 0, "message": "success", "data": {"list": [{"file_name": "父子刑警.S01E01.mkv", "fid": "f101", "dir": False}]}},
            ],
        ),
        patch.object(
            c189,
            "_request_json",
            return_value={
                "res_code": 0,
                "errorCode": "0",
                "errorMsg": "",
                "fileDownloadUrl": "https://cdn.ctyunxs.cn/file/f101.mkv",
            },
        ),
    ):
        res = c189.resolve_download_by_path("/媒体库/父子刑警.S01E01.mkv")
    assert res["url"] == "https://cdn.ctyunxs.cn/file/f101.mkv"
    assert res["fid"] == "f101"


def test_stage_f_dl2_bypass_302_contract(db_session, monkeypatch):
    from app.db.session import get_db
    from app.main import app

    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl2_redirect.dl2_stats.reset()
    monkeypatch.setattr(dl2_redirect, "_resolve_189_final_cdn_url", lambda url, user_agent="": (url, 1.2, 302))

    acc_189 = DriveAccount(
        name="天翼主力",
        drive_type="cloud189",
        cookie="ssoncookie=ok",
        config_json=json.dumps({"ssoncookie": "ok", "lsdir_cache_path": "/媒体库"}),
        enabled=True,
        is_default=True,
        runtime_status="active",
    )
    db_session.add(acc_189)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    fake_189 = MagicMock()
    fake_189.is_active = True
    # 模拟 R2-133 场景：首个候选 /电视剧/... 报路径不存在，第二个候选 /媒体库/电视剧/... 成功命中
    def _resolve_by_path(cand, user_agent=""):
        if cand == "/媒体库/电视剧/父子刑警.S01E01.mkv":
            return {"url": "https://cdn.ctyunxs.cn/file/show.mkv", "fid": "fid_189_1"}
        raise RuntimeError(f"路径不存在: {cand}")

    fake_189.resolve_download_by_path.side_effect = _resolve_by_path

    try:
        dl2_tok = dl2_redirect.get_dl2_playback_options(db_session).get("dl2_url_token") or ""
        tok_hdr = {"X-DL2-Token": dl2_tok} if dl2_tok else {}
        client = TestClient(app, raise_server_exceptions=False)
        with patch.object(AdapterFactory, "create_adapter", return_value=fake_189):
            # 1) R2-133: 189 miss（首候选失败自动遍历次候选命中）-> 307 + CDN Location + X-DL2-Cache: miss
            r1 = client.get(
                "/dl2/189/%E7%94%B5%E8%A7%86%E5%89%A7/%E7%88%B6%E5%AD%90%E5%88%91%E8%AD%A6.S01E01.mkv",
                headers=tok_hdr,
                follow_redirects=False,
            )
            assert r1.status_code == 302
            assert "ctyunxs.cn" in r1.headers["location"]
            assert r1.headers["x-dl2-cache"] == "miss"
            assert r1.headers["x-dl2-drive"] == "189"
            assert r1.headers["x-dl2-fid"] == "fid_189_1"

            # 2) 189 second hit -> X-DL2-Cache: hit & HEAD -> 200 (v2.31.1 D-3: 避免跟随 307 触发 S3 GET-only 403)
            r2 = client.get(
                "/dl2/189/%E7%94%B5%E8%A7%86%E5%89%A7/%E7%88%B6%E5%AD%90%E5%88%91%E8%AD%A6.S01E01.mkv",
                headers=tok_hdr,
                follow_redirects=False,
            )
            assert r2.status_code == 302
            assert r2.headers["x-dl2-cache"] == "hit"
            r_head = client.head(
                "/dl2/189/%E7%94%B5%E8%A7%86%E5%89%A7/%E7%88%B6%E5%AD%90%E5%88%91%E8%AD%A6.S01E01.mkv",
                headers=tok_hdr,
                follow_redirects=False,
            )
            assert r_head.status_code == 200
            assert r_head.headers.get("accept-ranges") == "bytes"

            # 3) v2.31.0+: quark 已接入 /dl2/ 流式反代；未配置 quark 账号时返回 503 DL2_NO_ACCOUNT
            rq = client.get("/dl2/quark/any/file.mkv", headers=tok_hdr, follow_redirects=False)
            assert rq.status_code == 503
            rq_body = rq.json()
            assert rq_body["code"] == "DL2_NO_ACCOUNT"

            # 4) 未知网盘类型 -> 501 DL2_DRIVE_UNSUPPORTED
            r_unknown = client.get("/dl2/unknown_drv/foo.mkv", headers=tok_hdr, follow_redirects=False)
            assert r_unknown.status_code == 501
            assert r_unknown.json()["code"] == "DL2_DRIVE_UNSUPPORTED"

            # 5) 路径穿越 -> 400 DL2_INVALID_PATH
            r_bad = client.get("/dl2/189/a/..%2Fb.mkv", headers=tok_hdr, follow_redirects=False)
            assert r_bad.status_code == 400
            assert r_bad.json()["code"] == "DL2_INVALID_PATH"

            # 6) 缺失文件 -> 404 DL2_PATH_NOT_FOUND
            r404 = client.get("/dl2/189/not-exists.mkv", headers=tok_hdr, follow_redirects=False)
            assert r404.status_code == 404
            assert r404.json()["code"] == "DL2_PATH_NOT_FOUND"

            # 7) R2-133: 上游非 404 异常透出异常类型名且剥离 URL
            fake_189.resolve_download_by_path.side_effect = ValueError("upstream fail https://secret.example/x?k=1")
            r502 = client.get("/dl2/189/boom.mkv?nocache=1", headers=tok_hdr, follow_redirects=False)
            assert r502.status_code == 502
            body502 = r502.json()
            assert body502["code"] == "DL2_UPSTREAM_FAILED"
            assert "ValueError:" in (body502.get("detail") or "")
            assert "secret.example" not in (body502.get("detail") or "")

            # 8) DL2_ENABLED=0 -> 503 DL2_DISABLED
            monkeypatch.setenv("DL2_ENABLED", "0")
            r503 = client.get("/dl2/189/a.mkv", headers=tok_hdr, follow_redirects=False)
            assert r503.status_code == 503
            assert r503.json()["code"] == "DL2_DISABLED"
            monkeypatch.delenv("DL2_ENABLED", raising=False)

            # 9) stats 快照包含 8 盘 supported_drives & 错误统计
            snap = dl2_redirect.dl2_stats.snapshot()
            assert snap["enabled"] is True
            assert "189" in snap["supported_drives"]
            assert "quark" in snap["supported_drives"]
            assert snap["hits"] >= 2
            assert snap["misses"] >= 1
            assert snap["errors_by_code"].get("DL2_NO_ACCOUNT", 0) >= 1
            assert snap["errors_by_code"].get("DL2_DRIVE_UNSUPPORTED", 0) >= 1
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_stage_g_r2135_legacy_backup_schedule_include_secrets_migration(db_session, caplog):
    """R2-135: 历史 backup_schedule 行含 include_secrets=true 自动收敛为 false；用户显式开启 true 保留并打警告。"""
    from app.models.system_config import SystemConfig
    from app.services import backup_scheduler

    # 模拟 v2.18.x 历史配置行（无 _include_secrets_explicit 标记）
    db_session.add(
        SystemConfig(
            config_key=backup_scheduler.BACKUP_SCHEDULE_CONFIG_KEY,
            config_json=json.dumps({"enabled": True, "hour": 4, "minute": 50, "keep": 7, "include_secrets": True}),
        )
    )
    db_session.commit()

    with caplog.at_level("WARNING"):
        migrated = backup_scheduler.migrate_legacy_backup_schedule_secrets(db_session)
    db_session.commit()
    assert migrated is True
    cfg_after = backup_scheduler.load_backup_schedule_config(db_session)
    assert cfg_after["include_secrets"] is False
    assert any("include_secrets=true" in rec.message for rec in caplog.records)

    # 用户显式 PUT include_secrets=true 后不再被自动覆盖，且读取时仍输出 warn
    backup_scheduler.save_backup_schedule_config(db_session, {"include_secrets": True})
    db_session.commit()
    assert backup_scheduler.migrate_legacy_backup_schedule_secrets(db_session) is False
    caplog.clear()
    with caplog.at_level("WARNING"):
        cfg_explicit = backup_scheduler.load_backup_schedule_config(db_session)
    assert cfg_explicit["include_secrets"] is True
    assert any("建议改为 false" in rec.message for rec in caplog.records)


# ==================== Stage G: 23 / 24 凭据硬化 ====================


def test_stage_g_backup_excludes_secrets_by_default_and_legacy_cleanup(db_session, tmp_path, monkeypatch):
    # 建一个含敏感 cookie 的真实临时 SQLite DB 验证第 23 条脱敏
    live_db = tmp_path / "app.db"
    conn = sqlite3.connect(str(live_db))
    conn.execute("CREATE TABLE drive_accounts (id INTEGER PRIMARY KEY, cookie TEXT, config_json TEXT)")
    conn.execute(
        "INSERT INTO drive_accounts VALUES (1, 'SUPER_SECRET_COOKIE=12345', ?)",
        (json.dumps({"cookie": "SUPER_SECRET_COOKIE=12345", "lsdir_cache_path": "/媒体库"}),),
    )
    conn.commit()
    conn.close()
    (tmp_path / "secrets.json").write_text('{"jwt_secret_key": "topsecret"}', encoding="utf-8")

    monkeypatch.setattr(backup_restore, "_resolve_sqlite_path", lambda: live_db)
    monkeypatch.setattr(backup_restore, "backup_dir", lambda: tmp_path / "backups")
    (tmp_path / "backups").mkdir(exist_ok=True)
    monkeypatch.setattr(backup_restore.settings, "app_data_dir", str(tmp_path))

    res = backup_restore.create_backup_snapshot(db_session, tag="hardening")
    assert "secrets.json" not in res["files"]
    zip_path = tmp_path / "backups" / res["filename"]
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert "secrets.json" not in zf.namelist()
        snap_bytes = zf.read("database.sqlite3")
        assert b"SUPER_SECRET_COOKIE" not in snap_bytes
        extracted = tmp_path / "check_snap.db"
        extracted.write_bytes(snap_bytes)
        chk = sqlite3.connect(str(extracted))
        row = chk.execute("SELECT cookie, config_json FROM drive_accounts WHERE id = 1").fetchone()
        chk.close()
        assert row[0] == ""
        cfg_snap = json.loads(row[1])
        assert "cookie" not in cfg_snap
        assert cfg_snap.get("lsdir_cache_path") == "/媒体库"

    # 第 24 条：清理历史明文密码与掩码残渣并落 oplog
    acc_legacy = DriveAccount(
        name="天翼旧号",
        drive_type="cloud189",
        cookie="SSON=REAL_LONG_TOKEN",
        config_json=json.dumps(
            {
                "username": "13800138000",
                "password": "LegacyPlainPassword123",
                "ssoncookie": "e3ad****282f",
                "SSON": "REAL_LONG_TOKEN",
            }
        ),
        enabled=True,
    )
    db_session.add(acc_legacy)
    db_session.commit()

    clean_res = credentials_health.cleanup_legacy_drive_account_secrets(db_session)
    db_session.commit()
    assert clean_res["cleaned_accounts"] >= 1
    db_session.refresh(acc_legacy)
    after_cfg = json.loads(acc_legacy.config_json)
    assert after_cfg["password"] == ""
    assert after_cfg["ssoncookie"] == ""
    assert after_cfg["SSON"] == "REAL_LONG_TOKEN"
    oplog = (
        db_session.query(OperationLog)
        .filter_by(module="credentials", action="cleanup_legacy")
        .order_by(OperationLog.id.desc())
        .first()
    )
    assert oplog is not None
