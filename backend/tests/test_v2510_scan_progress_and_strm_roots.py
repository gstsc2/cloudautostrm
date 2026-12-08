"""v2.51.0 专项回归测试：115 扁平快扫进度/取消、双路径透出、STRM 扫描根对齐与并发扫盘早判。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.routes.drive_accounts import _out as drive_account_out
from app.db import session as db_session_mod
from app.db.base import Base
from app.db.session import SessionLocal
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.models.drive_account import DriveAccount
from app.services import dl302_strm
from app.services import drive_account_lsdir_refresh_status as refresh_status
from app.services.background_jobs import background_job_manager
from app.services.dl302_settings import update_dl302_setting
from app.services.drive_account_lsdir_scan import _build_refresh_progress_hook
from app.services.lsdir_engine.cloud115_fast import scan_115_flat_subtree


@pytest.fixture(autouse=True)
def _isolate_v2510_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng = create_engine(
        f"sqlite:///{(tmp_path / 'v2510.db').as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    LocalSess = sessionmaker(bind=eng, autoflush=False, future=True)
    monkeypatch.setattr(sys.modules[__name__], "SessionLocal", LocalSess)
    monkeypatch.setattr(db_session_mod, "SessionLocal", LocalSess)
    try:
        yield
    finally:
        background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
        eng.dispose()


class _FakeResp:
    def __init__(self, payload: dict[str, Any]):
        self.status_code = 200
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_115_flat_scan_page_progress_cancel_and_3arg_hook(monkeypatch):
    """Bug ①: 115 扁平快扫逐页回报进度、响应 cancel_event，且兼容 3 参进度钩子不抛 ValueError。"""
    adapter = Cloud115Adapter(cookie="UID=1; CID=2; SEID=3")
    page_calls: list[tuple[int, int, int]] = []
    cancel_ev = threading.Event()

    def _fake_request(_session, method, url, **kwargs):
        assert method == "GET" and url.endswith("/files")
        params = dict(kwargs.get("params") or {})
        offset = int(params.get("offset") or 0)
        if offset == 0:
            batch = [
                {"fid": f"f{i}", "cid": "201", "n": f"Movie{i}.mkv", "s": 1024, "pc": f"pc{i}"}
                for i in range(1150)
            ]
            return _FakeResp({"state": True, "count": 2300, "data": batch})
        return _FakeResp({"state": True, "count": 2300, "data": []})

    monkeypatch.setattr(adapter, "_request", _fake_request)

    def _on_page(pages: int, fetched: int, total_cnt: int) -> None:
        page_calls.append((pages, fetched, total_cnt))
        cancel_ev.set()

    res = adapter.list_subtree_files_flat(
        "100",
        max_pages=5,
        on_page_progress=_on_page,
        cancel_event=cancel_ev,
    )
    assert res["code"] == 0
    assert res["paused"] is True
    assert page_calls == [(1, 1150, 2300)]

    # 验证 scan_115_flat_subtree 兼容 3 参进度钩子（stats_obj, current_path, pending_dirs）
    with SessionLocal() as db:
        acc = DriveAccount(name="acc_115_flat_hook", drive_type="115", cookie="UID=1", enabled=True)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        acc_id = int(acc.id)

    hook_events: list[tuple[int, int, str, int]] = []

    def _three_arg_hook(stats_obj: Any, current_path: str, pending_dirs: int) -> None:
        hook_events.append(
            (
                int(getattr(stats_obj, "scanned_dirs", 0)),
                int(getattr(stats_obj, "cached_items", 0)),
                str(current_path),
                int(pending_dirs),
            )
        )

    class _FakeFlatAdapter:
        def list_subtree_files_flat(
            self,
            root_cid: str,
            *,
            max_pages: int = 150,
            on_page_progress=None,
            cancel_event=None,
        ):
            if on_page_progress is not None:
                on_page_progress(1, 2, 2)
            return {
                "code": 0,
                "truncated": False,
                "pages": 1,
                "data": {
                    "list": [
                        {"fid": "f1", "parent_fid": "d1", "file_name": "A.mkv", "dir": False, "size": 2048, "pickcode": "p1"},
                        {"fid": "f2", "parent_fid": "d1", "file_name": "B.mkv", "dir": False, "size": 4096, "pickcode": "p2"},
                    ]
                },
            }

        def get_dir_path_by_cid(self, cid: str):
            return {
                "cid": cid,
                "path": "/Emby/Movies",
                "ancestors": [("0", "/"), ("100", "/Emby"), (cid, "/Emby/Movies")],
            }

    scan_res = scan_115_flat_subtree(
        _FakeFlatAdapter(),
        account_id=acc_id,
        root_fid="100",
        base_path="/Emby",
        progress_hook=_three_arg_hook,
    )
    assert scan_res["ok"] is True
    assert any("115 扁平第 1 页" in ev[2] and ev[1] == 2 for ev in hook_events)


def test_refresh_progress_hook_handles_1arg_dict_and_3arg_stats():
    """Bug ①: _build_refresh_progress_hook 同时兼容 1 参 dict 与 3 参 (ScanStats, path, pending)。"""
    aid = 987651
    refresh_status.clear_status(aid)
    refresh_status.mark_running(aid, drive_type="115", kind=refresh_status.KIND_FULL, source="test", savepath="/Emby")

    delegated: list[tuple[int, int, str, int]] = []

    def _delegate(st: Any, cur_path: str, pending_q: int) -> None:
        delegated.append((int(st.scanned_dirs), int(st.cached_items), str(cur_path), int(pending_q)))

    hook = _build_refresh_progress_hook(aid, delegate=_delegate)
    hook(
        {
            "scanned_dirs": 3,
            "cached_items": 3450,
            "pending_dirs": 4,
            "current_path": "/Emby (115 扁平第 3 页 · 已拉取 3450/8000 文件)",
        }
    )
    st1 = refresh_status.get_status(aid)
    assert st1["scanned_dirs"] == 3
    assert st1["cached_items"] == 3450
    assert "115 扁平第 3 页" in st1["current_path"]

    hook(SimpleNamespace(scanned_dirs=10, cached_items=4000), "/Emby/Movies", 1)
    st2 = refresh_status.get_status(aid)
    assert st2["scanned_dirs"] == 10
    assert st2["cached_items"] == 4000
    assert st2["current_path"] == "/Emby/Movies"
    assert len(delegated) == 2
    refresh_status.clear_status(aid)


def test_drive_account_out_dual_paths_and_115_field_labels():
    """Bug ② & Bug ⑤: DriveAccountOut 同时暴露动态/静态/STRM 路径，且 115 生活事件字段文案不矛盾。"""
    with SessionLocal() as db:
        acc = DriveAccount(
            name="acc_115_dual_paths",
            drive_type="115",
            cookie="UID=1",
            enabled=True,
            config_json=json.dumps(
                {
                    "default_transfer_dir": "/CMS/待转存目录",
                    "default_library_root": "/Emby",
                },
                ensure_ascii=False,
            ),
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)
        out = drive_account_out(acc)
        assert out.lsdir_cache_base_path == "/CMS/待转存目录"
        assert out.lsdir_cache_static_base_path == "/Emby"
        assert out.strm_scan_base_path == "/Emby"

    fields = {f["key"]: f for f in Cloud115Adapter.config_fields}
    assert "分钟级" in str(fields["life_delta_enabled"]["label"])
    assert "秒级" not in str(fields["life_delta_enabled"]["label"])
    assert "15–120 秒" in str(fields["life_realtime_enabled"]["label"])


def test_run_strm_sync_scans_strm_roots_and_handles_busy_scan(monkeypatch, tmp_path):
    """Bug ③ & Bug ④: STRM 同步直接扫 STRM 扫描根（/Emby）而非动态转存目录，且账号已在扫盘时给出清晰提示。"""
    from app.services import dl302_settings

    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(dl302_settings, "validate_strm_root_dir", lambda v: str(v))
    monkeypatch.setattr("app.core.net_safety.validate_strm_root_path", lambda p: strm_root.resolve())
    with SessionLocal() as db:
        update_dl302_setting(
            db,
            payload={
                "strm_enabled": True,
                "strm_root_dir": str(strm_root),
                "strm_prefix_url": "http://127.0.0.1:5116",
                "dl2_strm_drives": ["115"],
            },
        )
        acc = DriveAccount(
            name="acc_115_strm_root",
            drive_type="115",
            cookie="UID=1; CID=2; SEID=3",
            enabled=True,
            runtime_status="active",
            config_json=json.dumps(
                {
                    "cookie": "UID=1; CID=2; SEID=3",
                    "default_transfer_dir": "/CMS/待转存目录",
                    "default_library_root": "/Emby",
                },
                ensure_ascii=False,
            ),
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)
        acc_id = int(acc.id)

    # Case A: 账号当前已在后台刷新缓存 -> 立即提示而非误报「目录缓存为 0」
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.is_account_scan_running",
        lambda aid: int(aid) == acc_id,
    )
    with SessionLocal() as db:
        res_busy = dl302_strm.run_strm_sync(db, mode="full", account_ids=[acc_id])
    assert "正在后台刷新目录缓存" in str(res_busy.get("message") or "")

    # Case B: 未在扫盘 -> refresh_drive_account_lsdir_paths 收到的 savepath 应为 "/Emby"（绝非 "/CMS/待转存目录"）
    recorded_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.is_account_scan_running",
        lambda _aid: False,
    )

    def _fake_refresh_paths(account_id: int, **kwargs):
        recorded_calls.append(
            {
                "account_id": int(account_id),
                "savepath": kwargs.get("savepath"),
                "include_static_base": kwargs.get("include_static_base"),
            }
        )
        return SimpleNamespace(
            scanned_dirs=1,
            cached_items=0,
            failed_dirs=0,
            pending_dirs=0,
            paused=False,
            last_error="",
        )

    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
        _fake_refresh_paths,
    )
    with SessionLocal() as db:
        dl302_strm.run_strm_sync(db, mode="full", account_ids=[acc_id])
    assert len(recorded_calls) == 1
    assert recorded_calls[0]["savepath"] == "/Emby"
    assert recorded_calls[0]["include_static_base"] is False


def test_wash_rules_custom_scoring_and_cross_time_upgrade():
    """v2.51.0: 可视化自定义洗版规则评分（自定义清晰度顺序/片源/加分标签/黑名单/体积偏好）与跨时间智能洗版。"""
    from app.services.monitor_organize import applier
    from app.services.monitor_organize.wash_rules import compare_for_upgrade, score_candidate

    # 1. 省空间 1080p 规则：1080p 排在 2160p 前面 + 小体积优先 + 枪版黑名单
    compact_rules = {
        "resolution_order": ["1080p", "2160p", "720p", "480p"],
        "source_order": ["webdl", "webrip", "bluray", "hdtv", "remux"],
        "prefer_tags": ["hevc", "cn_sub"],
        "prefer_keywords": ["FRDS"],
        "exclude_keywords": ["tc", "ts", "枪版"],
        "reject_excluded": True,
        "size_preference": "smaller",
        "min_size_mb": 100,
        "max_size_mb": 8192,
    }
    s_1080 = score_candidate("Movie.2024.1080p.WEB-DL.HEVC.FRDS.mkv", 2 * 1024 ** 3, compact_rules)
    s_4k = score_candidate("Movie.2024.2160p.Remux.mkv", 25 * 1024 ** 3, compact_rules)
    s_tc = score_candidate("Movie.2024.1080p.TC.枪版.mkv", 2 * 1024 ** 3, compact_rules)
    assert s_1080.sort_key > s_4k.sort_key
    assert s_tc.excluded is True and s_tc.sort_key < s_4k.sort_key

    # 2. 跨时间智能洗版：4K DV 胜过 1080p；反之 1080p 不覆盖 4K
    win_up, detail_up = compare_for_upgrade(
        incoming_name="Movie.2024.2160p.DV.Remux.mkv",
        incoming_size=28 * 1024 ** 3,
        existing_name="Movie.2024.1080p.WEB-DL.mkv",
        existing_size=3 * 1024 ** 3,
    )
    assert win_up is True and "2160p" in detail_up

    win_down, _ = compare_for_upgrade(
        incoming_name="Movie.2024.1080p.WEB-DL.mkv",
        incoming_size=3 * 1024 ** 3,
        existing_name="Movie.2024.2160p.DV.Remux.mkv",
        existing_size=28 * 1024 ** 3,
    )
    assert win_down is False

    # 3. applier.execute_item(conflict_policy="upgrade"): 高优替换旧版→旧版进 /冗余，低优→新版进 /冗余
    class _FakeUpgradeAdapter:
        supports_move = True

        def __init__(self, fail_new_move: bool = False):
            self.fail_new_move = fail_new_move
            self.dirs: dict[str, str] = {"/": "0", "/媒体库": "d_lib", "/媒体库/电影": "d_mov", "/冗余": "d_red"}
            self.dir_entries: dict[str, list[dict[str, Any]]] = {
                "d_mov": [{"fid": "old_1", "file_name": "Movie (2024).mkv", "dir": False, "size": 3 * 1024 ** 3}],
                "d_red": [],
            }
            self.moves: list[tuple[list[str], str]] = []
            self.renames: list[tuple[str, str]] = []

        def get_fids(self, paths):
            return [{"file_path": p, "fid": self.dirs[p]} for p in paths if p in self.dirs]

        def mkdir(self, path):
            clean = "/" + str(path or "").strip("/")
            new_fid = f"d_{clean}"
            self.dirs[clean] = new_fid
            self.dir_entries.setdefault(new_fid, [])
            return {"code": 0, "data": {"fid": new_fid}}

        def ls_dir(self, fid, **_kwargs):
            return {"code": 0, "data": {"list": list(self.dir_entries.get(fid, []))}}

        def rename(self, fid, new_name):
            self.renames.append((str(fid), str(new_name)))
            return {"code": 0, "data": {"fid": str(fid)}}

        def move_files(self, fids, target_dir_fid):
            self.moves.append((list(fids), str(target_dir_fid)))
            if self.fail_new_move and "new_4k" in fids and target_dir_fid == "d_mov":
                return {"code": 500, "message": "simulated move error"}
            return {"code": 0, "data": {"fid": str(fids[0])}}

    # 3a. 新版 4K 胜出 -> 旧版移入 /冗余，新版入库
    ad1 = _FakeUpgradeAdapter()
    out_up = applier.execute_item(
        ad1,
        fid="new_4k",
        origin_name="Movie.2024.2160p.DV.Remux.mkv",
        target_name="Movie (2024).mkv",
        rel_dir="电影",
        target_root="/媒体库",
        conflict_policy="upgrade",
        dry_run=False,
        source_size=28 * 1024 ** 3,
        redundant_root="/冗余",
        redundant_layout="flat",
        existing_origin_name="Movie.2024.1080p.WEB-DL.mkv",
    )
    assert out_up.status == "applied"
    assert out_up.old_redundant_path.startswith("/冗余/电影/")
    assert any("old_1" in mv[0] for mv in ad1.moves)

    # 3b. 新版 720p 落败 -> 库内不动，新版直接移入 /冗余
    ad2 = _FakeUpgradeAdapter()
    out_keep = applier.execute_item(
        ad2,
        fid="new_720",
        origin_name="Movie.2024.720p.HDTV.mkv",
        target_name="Movie (2024).mkv",
        rel_dir="电影",
        target_root="/媒体库",
        conflict_policy="upgrade",
        dry_run=False,
        source_size=1 * 1024 ** 3,
        redundant_root="/冗余",
        redundant_layout="flat",
        existing_origin_name="Movie.2024.1080p.WEB-DL.mkv",
    )
    assert out_keep.status == "redundant"
    assert out_keep.dest_path.startswith("/冗余/电影/")
    assert all("old_1" not in mv[0] for mv in ad2.moves)

    # 3c. 新版入库移动失败 -> 自动将旧版从 /冗余 移回目标库（防双失丢片）
    ad3 = _FakeUpgradeAdapter(fail_new_move=True)
    out_fail = applier.execute_item(
        ad3,
        fid="new_4k",
        origin_name="Movie.2024.2160p.DV.Remux.mkv",
        target_name="Movie (2024).mkv",
        rel_dir="电影",
        target_root="/媒体库",
        conflict_policy="upgrade",
        dry_run=False,
        source_size=28 * 1024 ** 3,
        redundant_root="/冗余",
        redundant_layout="flat",
        existing_origin_name="Movie.2024.1080p.WEB-DL.mkv",
    )
    assert out_fail.status == "failed"
    assert any("old_1" in mv[0] and mv[1] == "d_mov" for mv in ad3.moves)
