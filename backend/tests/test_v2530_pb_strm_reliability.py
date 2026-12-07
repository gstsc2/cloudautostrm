"""v2.53.0 回归测试：PB 级 STRM 扫盘零遗漏、502 根因修复与 115 流式扁平建库。"""

from __future__ import annotations

from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from app.db.session import SessionLocal
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl302_strm import _build_sync_integrity_report
from app.services.drive_account_lsdir_cache import upsert_drive_account_lsdir_items
from app.services.drive_account_lsdir_scan import TargetPathSpec, _refresh_account_paths
from app.services.drive_account_lsdir_static_state import load_lsdir_scan_checkpoint
from app.services.lsdir_engine.cloud115_fast import (
    clear_115_flat_checkpoint,
    load_115_flat_checkpoint,
    scan_115_flat_subtree,
)
from app.services.lsdir_engine.profiles import get_drive_scan_profile


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_nginx_and_uvicorn_keepalive_502_guard() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    nginx_conf = (REPO_ROOT / "default").read_text(encoding="utf-8")

    # 双 Uvicorn 进程（8000 控制面 + 8001 播放面）均须显式设置 --timeout-keep-alive 75 --backlog 2048
    assert dockerfile.count("--timeout-keep-alive 75 --backlog 2048") >= 2
    # Nginx upstream keepalive_timeout 必须严格小于 Uvicorn 75s，消除半关连接写撞 502
    assert "keepalive_timeout 55s;" in nginx_conf
    assert nginx_conf.count("proxy_next_upstream error timeout invalid_header http_502;") >= 2
    assert nginx_conf.count("proxy_next_upstream_tries 2;") >= 2


def test_115_profile_balanced_rps() -> None:
    prof = get_drive_scan_profile("115")
    assert prof.default_rps == pytest.approx(1.0)
    assert prof.min_rps <= 0.5
    assert prof.max_rps >= 2.0


def test_115_flat_retries_transient_502_and_streams_pages() -> None:
    adapter = Cloud115Adapter({"cookie": "UID=1_A_1; CID=testcid; SEID=testseid"})
    adapter._logged_in = True

    calls: list[dict[str, Any]] = []
    page2_attempts = {"count": 0}
    page1_rows = [
        {"fid": f"f{i}", "cid": "d1", "n": f"Movie{i}.mkv", "s": 1000 + i, "sha": f"s{i}", "te": 1700000000 + i}
        for i in range(1150)
    ]

    def fake_request(session: Any, method: str, url: str, **kwargs: Any) -> Any:
        params = dict(kwargs.get("params") or {})
        calls.append(params)
        offset = int(params.get("offset") or 0)
        if offset == 0:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "state": True,
                    "count": 1151,
                    "data": page1_rows,
                },
            )
        page2_attempts["count"] += 1
        if page2_attempts["count"] == 1:
            return SimpleNamespace(
                status_code=502,
                json=lambda: {"state": False, "error": "502 Bad Gateway"},
            )
        if page2_attempts["count"] == 2:
            raise requests.exceptions.ConnectionError("Connection aborted by peer")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "state": True,
                "count": 1151,
                "data": [
                    {"fid": "f_last", "cid": "d2", "n": "MovieLast.mkv", "s": 3000, "sha": "slast", "te": 1700009999},
                ],
            },
        )

    adapter._request = fake_request  # type: ignore[method-assign]

    streamed_pages: list[tuple[int, int, int]] = []

    def on_page(pages: int, items: list[dict[str, Any]], next_offset: int, total_count: int) -> None:
        streamed_pages.append((pages, len(items), next_offset))

    res = adapter.list_subtree_files_flat(
        "100",
        max_pages=10,
        start_offset=0,
        on_page_items=on_page,
    )
    assert res["code"] == 0
    assert res["truncated"] is False
    assert res["pages"] == 2
    assert res["fetched"] == 1151
    assert res["data"]["list"] == []  # 流式模式下不把全量文件堆积到返回 list 中
    assert page2_attempts["count"] == 3  # 1 次 502 + 1 次断连后第 3 次成功
    assert streamed_pages == [(1, 1150, 1150), (2, 1, 1151)]


def test_115_get_dir_path_by_cid_retries_transient_502() -> None:
    adapter = Cloud115Adapter({"cookie": "UID=1_A_1; CID=testcid; SEID=testseid"})
    adapter._logged_in = True
    attempts = {"count": 0}

    def fake_request(session: Any, method: str, url: str, **kwargs: Any) -> Any:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return SimpleNamespace(status_code=502, json=lambda: {"state": False, "error": "502 Bad Gateway"})
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "state": True,
                "path": [
                    {"cid": "0", "name": "根目录"},
                    {"cid": "10", "name": "Emby"},
                    {"cid": "20", "name": "Movies"},
                ],
            },
        )

    adapter._request = fake_request  # type: ignore[method-assign]
    info = adapter.get_dir_path_by_cid("20")
    assert attempts["count"] == 2
    assert info is not None
    assert info["path"] == "/Emby/Movies"
    assert info["ancestors"] == [("0", "/"), ("10", "/Emby"), ("20", "/Emby/Movies")]


def test_115_flat_streaming_checkpoint_resume_and_safe_prune(monkeypatch: pytest.MonkeyPatch) -> None:
    account_id = 95301
    clear_115_flat_checkpoint(account_id, "100", "/Emby")

    # 预先写入一条已删除旧缓存 + 一条静态归档排除子树缓存
    with SessionLocal() as db:
        db.query(DriveAccountLsdirCache).filter(DriveAccountLsdirCache.account_id == account_id).delete()
        upsert_drive_account_lsdir_items(
            db,
            account_id=account_id,
            drive_type="115",
            parent_fid="100",
            parent_path="/Emby",
            items=[
                {"fid": "d_old", "name": "OldDir", "is_dir": True},
                {"fid": "d_static", "name": "Archive80T", "is_dir": True},
            ],
            prune_missing=True,
        )
        upsert_drive_account_lsdir_items(
            db,
            account_id=account_id,
            drive_type="115",
            parent_fid="d_old",
            parent_path="/Emby/OldDir",
            items=[{"fid": "f_stale", "name": "Gone.mkv", "is_dir": False, "size": 99}],
            prune_missing=True,
        )
        upsert_drive_account_lsdir_items(
            db,
            account_id=account_id,
            drive_type="115",
            parent_fid="d_static",
            parent_path="/Emby/Archive80T",
            items=[{"fid": "f_keep_static", "name": "Classic.mkv", "is_dir": False, "size": 500}],
            prune_missing=True,
        )
        db.commit()

    all_pages = [
        [
            {"fid": "f1", "parent_fid": "d1", "file_name": "A.mkv", "dir": False, "file_type": 1, "size": 111},
            {"fid": "f2", "parent_fid": "d1", "file_name": "B.mkv", "dir": False, "file_type": 1, "size": 222},
        ],
        [
            {"fid": "f3", "parent_fid": "d2", "file_name": "C.mkv", "dir": False, "file_type": 1, "size": 333},
        ],
    ]
    cancel_ev = threading.Event()

    class StreamingFlatAdapter:
        def list_subtree_files_flat(
            self,
            root_fid: str,
            *,
            page_size: int = 1150,
            max_pages: int = 2000,
            start_offset: int = 0,
            cancel_event: Any = None,
            progress_cb: Any = None,
            on_page_items: Any = None,
        ) -> dict[str, Any]:
            offset = int(start_offset or 0)
            pages_done = 0
            fetched = 0
            idx = 0 if offset == 0 else 1
            while idx < len(all_pages):
                if cancel_event is not None and cancel_event.is_set():
                    return {
                        "code": 0,
                        "data": {
                            "list": [],
                            "pages": pages_done,
                            "truncated": False,
                            "paused": True,
                            "fetched": fetched,
                            "next_offset": offset,
                            "total_count": 3,
                        },
                    }
                items = all_pages[idx]
                pages_done += 1
                fetched += len(items)
                offset += len(items)
                if on_page_items is not None:
                    on_page_items(pages_done, items, offset, 3)
                idx += 1
                if cancel_event is not None and cancel_event.is_set():
                    return {
                        "code": 0,
                        "data": {
                            "list": [],
                            "pages": pages_done,
                            "truncated": False,
                            "paused": True,
                            "fetched": fetched,
                            "next_offset": offset,
                            "total_count": 3,
                        },
                    }
            return {
                "code": 0,
                "data": {
                    "list": [],
                    "pages": pages_done,
                    "truncated": False,
                    "paused": False,
                    "fetched": fetched,
                    "next_offset": offset,
                    "total_count": 3,
                },
            }

        def get_dir_path_by_cid(self, cid: str, *, cancel_event: Any = None) -> dict[str, Any] | None:
            mapping = {
                "d1": {"cid": "d1", "path": "/Emby/Movies", "ancestors": [("0", "/"), ("100", "/Emby"), ("d1", "/Emby/Movies")]},
                "d2": {"cid": "d2", "path": "/Emby/TV", "ancestors": [("0", "/"), ("100", "/Emby"), ("d2", "/Emby/TV")]},
            }
            return mapping.get(str(cid))

    # 1) 第一次流式跑完第 1 页后暂停：应落库第 1 页并保存页级断点 offset=2，且不误删旧缓存
    adapter = StreamingFlatAdapter()
    monkeypatch.setattr("app.services.lsdir_engine.cloud115_fast._STREAM_FLUSH_FILES", 2)

    def pause_after_first_progress(payload: dict[str, Any]) -> None:
        if int(payload.get("cached_items") or 0) >= 2:
            cancel_ev.set()

    res_paused = scan_115_flat_subtree(
        adapter,
        account_id=account_id,
        root_fid="100",
        base_path="/Emby",
        excluded_subtrees=("/Emby/Archive80T",),
        cancel_event=cancel_ev,
        progress_hook=pause_after_first_progress,
        session_factory=SessionLocal,
    )
    assert res_paused["paused"] is True
    cp = load_115_flat_checkpoint(account_id, "100", "/Emby")
    assert cp is not None
    assert cp["next_offset"] == 2

    # 2) 从页级断点续扫第 2 页：完成后应清空页级断点并写入 f3（续扫段不触发激进剪枝）
    res_resume = scan_115_flat_subtree(
        adapter,
        account_id=account_id,
        root_fid="100",
        base_path="/Emby",
        excluded_subtrees=("/Emby/Archive80T",),
        session_factory=SessionLocal,
    )
    assert res_resume["ok"] is True
    assert res_resume["resumed_offset"] == 2
    assert load_115_flat_checkpoint(account_id, "100", "/Emby") is None

    # 3) 从 offset=0 完整跑一次：自动清理远端已删 f_stale，但绝对保护 excluded_subtrees (/Emby/Archive80T)
    res_full = scan_115_flat_subtree(
        adapter,
        account_id=account_id,
        root_fid="100",
        base_path="/Emby",
        excluded_subtrees=("/Emby/Archive80T",),
        session_factory=SessionLocal,
    )
    assert res_full["ok"] is True
    assert res_full["resumed_offset"] == 0
    assert res_full["pruned_stale"] >= 1

    with SessionLocal() as db:
        fids = {
            row[0]
            for row in db.query(DriveAccountLsdirCache.fid)
            .filter(DriveAccountLsdirCache.account_id == account_id)
            .all()
        }
        assert {"f1", "f2", "f3", "f_keep_static"}.issubset(fids)
        assert "f_stale" not in fids


def test_lsdir_scan_dead_letter_recovery_and_missed_checkpoint() -> None:
    account_id = 95302
    with SessionLocal() as db:
        db.query(DriveAccountLsdirCache).filter(DriveAccountLsdirCache.account_id == account_id).delete()
        db.commit()

    class FlakyDirAdapter:
        def __init__(self, fail_stubborn: bool) -> None:
            self.config = {"use_fast_flat_scan": False}
            self.fail_stubborn = fail_stubborn
            self.transient_calls = 0

        def get_fids(self, paths: list[str]) -> list[dict[str, Any]]:
            out = []
            for p in paths:
                if p == "/Media":
                    out.append({"file_path": "/Media", "fid": "r1"})
            return out

        def ls_dir(self, fid: str, **kwargs: Any) -> dict[str, Any]:
            if fid == "r1":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "d_ok", "name": "Healthy", "is_dir": True},
                            {"fid": "d_flaky", "name": "Transient", "is_dir": True},
                            {"fid": "d_bad", "name": "Stubborn", "is_dir": True},
                        ]
                    },
                }
            if fid == "d_ok":
                return {"code": 0, "data": {"list": [{"fid": "f_ok", "name": "Ok.mkv", "is_dir": False, "size": 100}]}}
            if fid == "d_flaky":
                self.transient_calls += 1
                # 首轮 4 次（1 初次 + 3 次瞬时目录内重试）全失败，进入末尾死信回炉后第 5 次成功恢复
                if self.transient_calls <= 4:
                    raise RuntimeError("HTTP 502 Bad Gateway from upstream")
                return {"code": 0, "data": {"list": [{"fid": "f_rec", "name": "Recovered.mkv", "is_dir": False, "size": 200}]}}
            if fid == "d_bad":
                if self.fail_stubborn:
                    raise RuntimeError("HTTP 502 Bad Gateway persistent")
                return {"code": 0, "data": {"list": [{"fid": "f_bad_ok", "name": "Finally.mkv", "is_dir": False, "size": 300}]}}
            return {"code": 0, "data": {"list": []}}

    # 场景 A：存在 1 个瞬时故障目录（末尾回炉自动恢复）+ 1 个顽固失败目录（落盘精准遗漏断点）
    adapter_a = FlakyDirAdapter(fail_stubborn=True)
    stats_a = _refresh_account_paths(
        account_id=account_id,
        drive_type="quark",
        adapter=adapter_a,
        target_paths=[TargetPathSpec(full_path="/Media", recursive=True, is_static=False)],
        lsdir_scope={"cache_base_path": "/Media", "lsdir_signature": "sig-v2530"},
        account_name="TestQuark",
    )
    assert stats_a.recovered_failed_dirs == 1
    assert stats_a.failed_dirs == 1
    assert stats_a.failed_dir_paths == ["/Media/Stubborn"]

    cp = load_lsdir_scan_checkpoint(account_id, "quark", base_path="/Media", signature="sig-v2530")
    assert cp is not None
    pending_paths = [item.get("full_path") for item in (cp.get("pending_queue") or []) if isinstance(item, dict)]
    assert pending_paths == ["/Media/Stubborn"]

    # 场景 B：一键补扫遗漏 —— 复用精准断点仅补扫 /Media/Stubborn 并零遗漏收官
    adapter_b = FlakyDirAdapter(fail_stubborn=False)
    stats_b = _refresh_account_paths(
        account_id=account_id,
        drive_type="quark",
        adapter=adapter_b,
        target_paths=[TargetPathSpec(full_path="/Media", recursive=True, is_static=False)],
        lsdir_scope={"cache_base_path": "/Media", "lsdir_signature": "sig-v2530"},
        account_name="TestQuark",
    )
    assert stats_b.resumed_from_checkpoint is True
    assert stats_b.failed_dirs == 0
    assert stats_b.failed_dir_paths == []

    with SessionLocal() as db:
        fids = {
            row[0]
            for row in db.query(DriveAccountLsdirCache.fid)
            .filter(DriveAccountLsdirCache.account_id == account_id)
            .all()
        }
        assert {"f_ok", "f_rec", "f_bad_ok"}.issubset(fids)


def test_sync_integrity_report_and_orphan_prune_lock() -> None:
    ok_report = _build_sync_integrity_report(
        dry_run=False,
        candidate_total=120,
        generated_files=120,
        refresh_errors=[],
        refresh_failed_dirs=0,
        refresh_failed_dir_paths=[],
        refresh_recovered_failed_dirs=2,
        empty_cache_accounts=[],
    )
    assert ok_report["complete"] is True
    assert ok_report["missing_count"] == 0
    assert ok_report["recovered_failed_dirs"] == 2

    bad_report = _build_sync_integrity_report(
        dry_run=False,
        candidate_total=120,
        generated_files=118,
        refresh_errors=[],
        refresh_failed_dirs=1,
        refresh_failed_dir_paths=["/Emby/Movies/Broken"],
        refresh_recovered_failed_dirs=1,
        empty_cache_accounts=[],
    )
    assert bad_report["complete"] is False
    assert bad_report["missing_count"] == 2
    assert bad_report["failed_dirs"] == 1
    assert bad_report["failed_dir_paths"] == ["/Emby/Movies/Broken"]
