"""v2.45.7 & v2.45.8 专项回归测试：
1. 静态大库父目录 mtime 低频轻探针（配置校验、基线/变更检测、写锁避让、诊断透出）
2. 后台异步全量不抽样 STRM 前缀审计作业（提交、流式扫描回填缓存、取消、错误码登记）
3. 全仓静默吞错基线清零（0/0）
4. 三大核心引擎纯拆薄重构 façade & monkeypatch 100% 向后兼容
"""

from __future__ import annotations

import json
import pathlib
import time

import pytest

from app.core.error_catalog import CATALOG
from app.core.errors import ApiError
from app.models.drive_account import DriveAccount
from app.services import cache_freshness_coordinator as cfc
from app.services import diagnostics, dl2_redirect, dl302_strm, static_library_probe
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.library_repair import service as lr_service


def test_error_catalog_registers_v2457_codes():
    assert "STATIC_PROBE_CONFIG_INVALID" in CATALOG
    assert "STRM_PREFIX_AUDIT_JOB_NOT_FOUND" in CATALOG


def test_swallow_baseline_zero_debt():
    backend_root = pathlib.Path(__file__).resolve().parent.parent
    baseline_path = backend_root / "scripts" / "swallow_baseline.json"
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert data["count"] == 0
    assert data["entries"] == []


def test_static_probe_config_load_save_and_validation(db_session):
    cfg = static_library_probe.load_static_library_probe_config(db_session)
    assert cfg["enabled"] is False
    assert cfg["interval_minutes"] == 360

    saved = static_library_probe.save_static_library_probe_config(
        db_session,
        {
            "enabled": True,
            "interval_minutes": 120,
            "max_top_dirs_per_account": 25,
            "account_ids": [2, 1, 2],
            "trigger_strm_sync": False,
        },
    )
    assert saved["enabled"] is True
    assert saved["interval_minutes"] == 120
    assert saved["account_ids"] == [1, 2]
    assert saved["trigger_strm_sync"] is False

    with pytest.raises(ApiError) as exc_info:
        static_library_probe.save_static_library_probe_config(
            db_session,
            {"interval_minutes": 5},
        )
    assert exc_info.value.code == "STATIC_PROBE_CONFIG_INVALID"


def test_static_probe_mtime_baseline_change_and_write_lock_skip(db_session, monkeypatch):
    acc = DriveAccount(
        name="静库测试115",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"default_library_root": "/媒体库"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    # 清理 coordinator 内 mtime 状态
    cfc._PARENT_MTIME_TOKENS.clear()

    mtime_state = {"movies": "1700000100", "tv": "1700000200"}
    ls_calls: list[str] = []
    mutated_calls: list[tuple[int, list[str]]] = []

    class _FakeAdapter:
        is_active = True

        def get_fids(self, paths):
            return [{"file_path": "/媒体库", "fid": "fid_root"}]

        def ls_dir(self, fid):
            ls_calls.append(str(fid))
            return {
                "code": 0,
                "data": {
                    "list": [
                        {"file_name": "电影", "dir": True, "fid": "d_mov", "updated_at": mtime_state["movies"]},
                        {"file_name": "电视剧", "dir": True, "fid": "d_tv", "updated_at": mtime_state["tv"]},
                        {"file_name": "readme.txt", "dir": False, "fid": "f_1", "size": 10},
                    ]
                },
            }

    monkeypatch.setattr(static_library_probe, "_create_probe_adapter", lambda target: _FakeAdapter())
    monkeypatch.setattr(
        static_library_probe,
        "notify_mutation",
        lambda target, paths, **kw: mutated_calls.append((int(target["id"]), list(paths))),
    )
    static_library_probe.save_static_library_probe_config(
        db_session,
        {"enabled": True, "trigger_strm_sync": False},
    )

    # 1) 首次运行：仅建基线，不触发补刷
    r1 = static_library_probe.run_static_library_mtime_probe(db_session, trigger="manual", dry_run=False)
    assert r1["ok"] is True
    assert r1["probed_accounts"] == 1
    assert r1["probed_dirs"] == 2
    assert r1["changed_count"] == 0
    assert mutated_calls == []
    assert len(ls_calls) == 1

    # 2) 二次运行（无变化）：0 补刷
    r2 = static_library_probe.run_static_library_mtime_probe(db_session, trigger="manual", dry_run=False)
    assert r2["changed_count"] == 0
    assert mutated_calls == []

    # 3) 仅修改 /媒体库/电影 的 mtime → 精准命中 1 个目录并派发 notify_mutation
    mtime_state["movies"] = "1700009999"
    r3 = static_library_probe.run_static_library_mtime_probe(db_session, trigger="manual", dry_run=False)
    assert r3["changed_count"] == 1
    assert r3["changed_dirs"][0]["path"] == "/媒体库/电影"
    assert len(mutated_calls) == 1
    assert mutated_calls[0] == (acc.id, ["/媒体库/电影"])

    # 4) 活跃写锁占用时自动跳过避让（0 次 ls_dir）
    prev_ls = len(ls_calls)
    with acquire_account_write(
        normalize_account_key(acc.name),
        paths=["/媒体库/电视剧"],
        owner="test_writer",
        wait_seconds=1.0,
    ):
        r4 = static_library_probe.run_static_library_mtime_probe(db_session, trigger="manual", dry_run=False)
    assert r4["skipped_busy"] == 1
    assert r4["probed_accounts"] == 0
    assert len(ls_calls) == prev_ls

    # 5) 诊断状态包含 static_library_probe
    diag = diagnostics.get_diagnostic_status(db_session)
    assert "static_library_probe" in diag
    assert diag["static_library_probe"]["total_changed_hits"] >= 1


def test_async_full_strm_prefix_audit_job(tmp_path, monkeypatch):
    strm_root = tmp_path / "strm"
    (strm_root / "movies").mkdir(parents=True)
    (strm_root / "movies" / "a.strm").write_text("http://192.168.1.10:5116/dl2/115/a.mkv\n", encoding="utf-8")
    (strm_root / "movies" / "b.strm").write_text("http://10.0.0.2:5116/dl2/189/b.mkv\n", encoding="utf-8")
    (strm_root / "movies" / "bad.strm").write_text("not-a-valid-url\n", encoding="utf-8")

    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda _db: {
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://192.168.1.10:5116",
        },
    )
    dl302_strm.invalidate_strm_prefix_audit_cache()

    snap = dl302_strm.submit_strm_prefix_audit_job()
    assert snap["ok"] is True
    assert snap["async"] is True
    job_id = snap["job_id"]

    deadline = time.monotonic() + 5.0
    final = None
    while time.monotonic() < deadline:
        cur = dl302_strm.get_strm_prefix_audit_job(job_id)
        if cur and cur.get("finished"):
            final = cur
            break
        time.sleep(0.05)

    assert final is not None
    assert final["status"] == "completed"
    res = final["result"]
    assert res["full_scan"] is True
    assert res["truncated"] is False
    assert res["total_files"] == 3
    assert res["invalid_files"] == 1
    assert res["mismatch"] is True
    assert len(res["entries"]) == 2

    # 完成后已回填缓存，常规 cached 接口直接命中全量结果
    cached = dl302_strm.audit_strm_prefixes_cached(force=False)
    assert cached["full_scan"] is True
    assert cached["total_files"] == 3

    # 不存在的 job_id 返回 None
    assert dl302_strm.get_strm_prefix_audit_job("nonexistent-job-id") is None


def test_v2458_monolith_split_facade_and_monkeypatch_compat(monkeypatch):
    # 1) dl302_strm façade 导出与 monkeypatch 兼容
    for sym in (
        "audit_strm_prefixes_cached",
        "submit_strm_prefix_audit_job",
        "preview_strm_directory",
        "preview_strm_file",
        "submit_strm_sync_job",
        "shutdown_strm_sync_executor",
        "PreviewBusyError",
    ):
        assert hasattr(dl302_strm, sym), f"dl302_strm missing {sym}"

    # 2) dl2_redirect façade 导出与 _PREWARM_INFLIGHT monkeypatch 兼容
    for sym in (
        "DL2_DRIVE_SPECS",
        "DL2_SUPPORTED",
        "DirectLink",
        "dl2_link_cache",
        "dl2_account_router",
        "dl2_stats",
        "extract_dl2_prewarm_targets",
        "prewarm_dl2_urls_async",
        "resolve_for_redirect",
        "should_force_quark_windowed_proxy",
    ):
        assert hasattr(dl2_redirect, sym), f"dl2_redirect missing {sym}"

    monkeypatch.setattr(dl2_redirect, "_PREWARM_INFLIGHT", True)
    skipped = dl2_redirect.prewarm_dl2_urls_async(
        ["http://127.0.0.1:5116/dl2/189/movies/a.mkv"],
        trigger="test",
        force_in_testing=True,
    )
    assert skipped == 0

    # 3) library_repair.service façade 导出完整
    for sym in (
        "preview_library_repair",
        "apply_library_repair",
        "submit_library_repair_preview_job",
        "submit_library_repair_apply_job",
        "get_library_repair_job",
        "cancel_library_repair_job",
        "list_repair_runs",
        "get_repair_run_detail",
        "rollback_library_repair",
        "recover_library_repair_jobs_on_startup",
        "shutdown_library_repair_executor",
    ):
        assert hasattr(lr_service, sym), f"library_repair.service missing {sym}"


def test_strm_output_subdir_validation_and_10_adapters():
    from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    from app.services.dl302_settings import validate_strm_output_subdir

    assert validate_strm_output_subdir("") == ""
    assert validate_strm_output_subdir("  /video/  ") == "video"
    assert validate_strm_output_subdir(r"\123\video/") == "123/video"

    for bad in ("../escape", "video/../x", "./video", "C:/video", "a<b", "bad:dir"):
        with pytest.raises(ValueError):
            validate_strm_output_subdir(bad)

    assert "strm_output_subdir" in BaseCloudDriveAdapter._NON_CREDENTIAL_CONFIG_KEYS
    for drive_type in ("115", "cloud189", "cloud139", "quark", "uc", "guangya", "123pan", "aliyun", "baidu", "xunlei"):
        meta = AdapterRegistry.get_drive_type_meta(drive_type)
        keys = [f.get("key") for f in (meta.get("config_fields") or [])]
        assert "strm_output_subdir" in keys, f"adapter {drive_type} missing strm_output_subdir field"


def test_strm_output_subdir_auto_flat_account_and_nfo(db_session, tmp_path):
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services.media_post.nfo import resolve_strm_rel_dir

    acc123 = DriveAccount(
        name="123主号",
        drive_type="123pan",
        cookie="authorization=Bearer fake",
        config_json=json.dumps(
            {
                "authorization": "Bearer fake",
                "lsdir_cache_path": "/video",
                "strm_scan_path": "/video",
                "strm_output_subdir": "video",
            }
        ),
        enabled=True,
        runtime_status="active",
    )
    acc115 = DriveAccount(
        name="115主号",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps(
            {
                "cookie": "UID=1;CID=2;SEID=3",
                "lsdir_cache_path": "/媒体库",
                "strm_scan_path": "/媒体库",
            }
        ),
        enabled=True,
        runtime_status="active",
    )
    db_session.add_all([acc123, acc115])
    db_session.commit()
    db_session.refresh(acc123)
    db_session.refresh(acc115)

    db_session.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc123.id,
                drive_type="123pan",
                fid="f1",
                parent_fid="d1",
                full_path="/video/4K/Demo.mkv",
                name="Demo.mkv",
                is_dir=False,
                size=1024,
            ),
            DriveAccountLsdirCache(
                account_id=acc115.id,
                drive_type="115",
                fid="f2",
                parent_fid="d2",
                full_path="/媒体库/115480/Show.S01E01.mkv",
                name="Show.S01E01.mkv",
                is_dir=False,
                size=2048,
            ),
        ]
    )
    db_session.commit()

    base_cfg = {
        "strm_root_dir": str(tmp_path / "strm"),
        "dl2_strm_drives": ["123pan", "115"],
        "dl2_url_token": "",
    }

    # 1) auto 模式：123 落到 video/4K/Demo.strm，直链仍指向 /dl/auto/4K/Demo.mkv；115 保持平铺
    auto_stats: dict = {}
    auto_tree, skipped = dl302_strm.build_auto_strm_tree(
        db_session, [acc123, acc115], "http://127.0.0.1:5116", base_cfg, stats_out=auto_stats
    )
    assert skipped == 0
    assert "video/4K/Demo.strm" in auto_tree
    assert "4K/Demo.strm" not in auto_tree
    assert auto_tree["video/4K/Demo.strm"] == "http://127.0.0.1:5116/dl/auto/4K/Demo.mkv"
    assert "115480/Show.S01E01.strm" in auto_tree

    # 2) independent + flat：123 落到 video/4K/Demo.strm，URL 走 /dl2/123/4K/Demo.mkv（v2.57.3 内置直链 fid 签名锚点）
    flat_tree, skipped_f, _ = dl302_strm.build_independent_strm_tree(
        db_session, [acc123, acc115], "http://127.0.0.1:5116", {**base_cfg, "strm_layout": "flat"}
    )
    assert skipped_f == 0
    flat_url = flat_tree["video/4K/Demo.strm"]
    assert flat_url.startswith("http://127.0.0.1:5116/dl2/123/4K/Demo.mkv?")
    assert "fid=f1" in flat_url and "sig=" in flat_url
    assert "115480/Show.S01E01.strm" in flat_tree

    # 3) independent + account：123 落到 123主号/video/4K/Demo.strm
    acc_tree, skipped_a, _ = dl302_strm.build_independent_strm_tree(
        db_session, [acc123], "http://127.0.0.1:5116", {**base_cfg, "strm_layout": "account"}
    )
    assert skipped_a == 0
    acc_url = acc_tree["123主号/video/4K/Demo.strm"]
    assert acc_url.startswith("http://127.0.0.1:5116/dl2/123/4K/Demo.mkv?")
    assert "fid=f1" in acc_url and "sig=" in acc_url

    # 4) NFO 本地相对目录推导与 strm_output_subdir 对齐
    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)
    assert (
        resolve_strm_rel_dir(
            strm_root,
            "/video/4K/Demo",
            "/video",
            account_name="123主号",
            strm_layout="flat",
            strm_output_subdir="video",
        )
        == "video/4K/Demo"
    )
    assert (
        resolve_strm_rel_dir(
            strm_root,
            "/video/4K/Demo",
            "/video",
            account_name="123主号",
            strm_layout="account",
            strm_output_subdir="video",
        )
        == "123主号/video/4K/Demo"
    )
