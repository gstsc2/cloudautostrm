"""v2.4.0 回归测试：覆盖 5 条 P0（R2-16 / R2-17 / R2-18 / R2-19 / R2-20）+ BUG-033 + L1/L2/L3 + F-054 路线 C。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app.extensions.runtime.drama_executor import DramaTaskExecutor
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.task_executor import TaskExecutor
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.models.workflow import Workflow
from app.schemas.task import TaskCreateIn
from app.services import drive_account_lsdir_scan, playback_collector, playback_records
from app.services.media_post import strm as strm_service
from app.services.workflows import engine as wf_engine


class _FakeShareFolderAdapter:
    """模拟夸克主流分享形态：分享根是文件夹（可带广告 .txt），子目录里是视频文件。"""

    DRIVE_TYPE = "quark"
    is_active = True
    nickname = "test-quark"

    def __init__(self, *, root_items: list[dict], subdir_items: dict[str, list[dict]]):
        self.root_items = root_items
        self.subdir_items = subdir_items
        self.saved_calls: list[tuple[str, list[str]]] = []
        self.created_dirs: list[str] = []
        self.savepath_fid = {"/": "0", "/in": "dest-root"}

    def init(self):
        return True

    def extract_url(self, url):
        return "pwd123", "", "0", None

    def get_stoken(self, pwd_id, passcode=""):
        return {"status": 200, "data": {"stoken": "st-ok"}}

    def get_detail(self, pwd_id, stoken, pdir_fid="0"):
        if str(pdir_fid or "0") in ("0", ""):
            return {"status": 200, "data": {"list": list(self.root_items)}}
        return {"status": 200, "data": {"list": list(self.subdir_items.get(str(pdir_fid), []))}}

    def get_fids(self, paths):
        return [{"file_path": p, "fid": "dest-root"} for p in paths]

    def ls_dir(self, fid, **kwargs):
        return {"status": 200, "data": {"list": []}}

    def mkdir(self, pdir_fid, name):
        self.created_dirs.append(name)
        return {"code": 0, "status": 200, "data": {"fid": f"dest-{name}"}}

    def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken):
        self.saved_calls.append((str(to_pdir_fid), list(fid_list)))
        return {
            "code": 0,
            "status": 200,
            "data": {"_sync": True, "save_as_top_fids": [f"saved-{fid}" for fid in fid_list]},
        }

    def rename(self, fid, name):
        return {"code": 0, "status": 200}


def test_r2_19_folder_share_without_update_subdir_auto_transfers():
    """R2-19 验收 1：分享根是文件夹（带广告 txt）且未配置任何正则/update_subdir，自动递归转存子目录内视频。"""
    adapter = _FakeShareFolderAdapter(
        root_items=[
            {"fid": "ad1", "file_name": "关注防走丢.txt", "share_fid_token": "tok-ad", "dir": False, "file": True},
            {"fid": "dir1", "file_name": "三体.2023.4K", "dir": True, "file": False},
        ],
        subdir_items={
            "dir1": [
                {"fid": "vid1", "file_name": "三体.S01E01.2160p.mkv", "share_fid_token": "tok1", "dir": False, "file": True},
            ]
        },
    )
    log = ExecutionLog()
    executor = DramaTaskExecutor(
        adapter=adapter,
        task_data={
            "task_type": "drama",
            "taskname": "三体子目录分享",
            "shareurl": "https://pan.quark.cn/s/pwd123",
            "savepath": "/in",
            "update_subdir": "",
            "pattern": "",
            "replace": "",
        },
        log=log,
    )
    tree = executor.execute()
    assert executor.transfer_count >= 1
    assert any("vid1" in fids for _dest, fids in adapter.saved_calls)
    assert "自动递归转存子目录" in log.render()
    assert tree.size() > 1


def test_r2_20_task_default_drama_and_generic_transfers():
    """R2-20：TaskCreateIn 默认 task_type=drama；存量 generic 任务同样执行真实转存而非空转。"""
    payload = TaskCreateIn(taskname="api-created", shareurl="https://pan.quark.cn/s/abc", savepath="/in")
    assert payload.task_type == "drama"

    adapter = _FakeShareFolderAdapter(
        root_items=[{"fid": "dir1", "file_name": "沙丘2.2024", "dir": True, "file": False}],
        subdir_items={"dir1": [{"fid": "m1", "file_name": "沙丘2.2024.2160p.mkv", "share_fid_token": "t1", "dir": False, "file": True}]},
    )
    task = Task(
        id=0,
        task_uid="u-generic-1",
        task_type="generic",
        taskname="legacy-generic",
        shareurl="https://pan.quark.cn/s/pwd123",
        savepath="/in",
        enabled=True,
    )
    log = ExecutionLog()
    exe = TaskExecutor(db=None)
    tree = exe._execute_drama_all_links(
        task=task,
        task_data={
            "task_type": "generic",
            "taskname": "legacy-generic",
            "shareurl": "https://pan.quark.cn/s/pwd123",
            "savepath": "/in",
        },
        adapter=adapter,
        log=log,
        persist_execution=False,
    )
    assert int(getattr(tree, "_transfer_count", 0) or 0) >= 1
    assert any("m1" in fids for _dest, fids in adapter.saved_calls)


def test_r2_16_targeted_static_path_rescan_and_cache_stale_guard(db_session, monkeypatch):
    """R2-16 + BUG-033/F-013：静态缓存子树定向刷新不再被 continue 丢弃；scanned_dirs==0 绝不静默成功。"""
    scope = {
        "cache_base_path": "/媒体库",
        "static_cache_base_path": "/媒体库/电影",
        "static_within_cache": True,
    }
    # 1) allow_static_path_rescan=False 时按旧规则跳过静态子树
    specs_off = drive_account_lsdir_scan._build_requested_target_specs(
        savepath="/媒体库/电影",
        relative_dir_paths=["沙丘2 (2024)"],
        recursive_savepath=False,
        lsdir_scope=scope,
        allow_static_path_rescan=False,
        include_static_base=False,
        include_cas_root_dir=False,
    )
    assert specs_off == []

    # 2) allow_static_path_rescan=True 时精确扫描目标子路径，既不丢弃也不盲目全扫整个 static_base_path
    specs_on = drive_account_lsdir_scan._build_requested_target_specs(
        savepath="/媒体库/电影",
        relative_dir_paths=["沙丘2 (2024)"],
        recursive_savepath=False,
        lsdir_scope=scope,
        allow_static_path_rescan=True,
        include_static_base=False,
        include_cas_root_dir=False,
    )
    paths_on = [s.full_path for s in specs_on]
    assert "/媒体库/电影/沙丘2 (2024)" in paths_on
    # 局部子目录定向刷新不覆盖 static_base_path 全局静态扫描状态
    child_spec = next(s for s in specs_on if s.full_path == "/媒体库/电影/沙丘2 (2024)")
    assert child_spec.is_static is False
    assert child_spec.recursive is True

    # 3) media_post.strm.generate_strm 必传 allow_static_path_rescan=True，且 scanned_dirs==0 时标 cache_stale
    acc = DriveAccount(name="quark-main", drive_type="quark", cookie="__puus=ok", config_json='{"cookie":"__puus=ok"}', enabled=True)
    db_session.add(acc)
    db_session.flush()
    src = MonitorSource(name="s1", source_type="account", account_name="quark-main", dir_path="/in", enabled=True)
    db_session.add(src)
    db_session.flush()
    task = MonitorOrganizeTask(name="t1", source_id=src.id, target_root="/媒体库/电影", action_type="move", mode="apply", enabled=True)
    db_session.add(task)
    db_session.add(DL302Setting(config_kv="StrmEnabled=true;StrmPrefixURL=http://127.0.0.1:5115/dl;StrmMode=standalone"))
    db_session.commit()

    captured_kwargs: dict = {}

    def _fake_refresh(account_id, **kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(scanned_dirs=0, cached_items=0)

    monkeypatch.setattr(drive_account_lsdir_scan, "refresh_drive_account_lsdir_paths", _fake_refresh)
    monkeypatch.setattr(
        strm_service,
        "maybe_auto_generate_dl302_strm",
        lambda db, source="monitor_organize": {"ok": True, "mode": "standalone", "generated_files": 0, "added_files": 0, "updated_files": 0, "message": "ok"},
    )
    log_lines: list[str] = []
    res = strm_service.generate_strm(
        db_session,
        log_lines,
        task=task,
        items=[SimpleNamespace(status="applied", target_dir="沙丘2 (2024)")],
    )
    assert captured_kwargs.get("allow_static_path_rescan") is True
    assert res["cache_scanned_dirs"] == 0
    assert res["reason"] == "cache_stale"
    assert any("扫描目录数为 0" in line for line in log_lines)


def test_r2_17_and_r2_18_three_step_workflow_green_and_zero_scan_fails(db_session, monkeypatch):
    """R2-17 + R2-18 验收 2 & 4：3 步工作流（整理 → 刷缓存 → 生成 STRM）全绿；刷缓存 0 目录必失败。"""
    acc = DriveAccount(
        name="quark-wf",
        drive_type="quark",
        cookie="__puus=ok",
        config_json=json.dumps({"cookie": "__puus=ok", "static_lsdir_cache_path": "/媒体库/电影"}),
        enabled=True,
    )
    db_session.add(acc)
    db_session.flush()
    src = MonitorSource(name="wf-src", source_type="account", account_name="quark-wf", dir_path="/in", enabled=True)
    db_session.add(src)
    db_session.flush()
    org_task = MonitorOrganizeTask(name="wf-org", source_id=src.id, target_root="/媒体库/电影", action_type="move", mode="apply", enabled=True)
    db_session.add(org_task)
    db_session.commit()

    from app.services.monitor_organize import runner as org_runner

    monkeypatch.setattr(
        org_runner,
        "run_task",
        lambda db, task, mode="apply", **kwargs: SimpleNamespace(
            status="success",
            items=[SimpleNamespace(status="applied", target_dir="沙丘2 (2024)")],
        ),
    )

    scan_state = {"dirs": 2, "items": 5, "kwargs": {}}

    def _fake_refresh(account_id, **kwargs):
        scan_state["kwargs"] = kwargs
        return SimpleNamespace(scanned_dirs=scan_state["dirs"], cached_items=scan_state["items"])

    monkeypatch.setattr(drive_account_lsdir_scan, "refresh_drive_account_lsdir_paths", _fake_refresh)
    monkeypatch.setattr(
        strm_service,
        "maybe_auto_generate_dl302_strm",
        lambda db, source="monitor_organize": {
            "ok": True,
            "mode": "standalone",
            "generated_files": 67,
            "added_files": 1,
            "updated_files": 0,
            "message": "已生成 67 个 STRM（新增 1）",
        },
    )

    wf = Workflow(
        uid="wf-3step-ok",
        name="整理刷缓存生成STRM",
        enabled=True,
        trigger_type="manual",
        on_failure="stop",
        steps_json=json.dumps(
            [
                {"module": "monitor_organize", "name": "整理", "enabled": True, "config": {"task_ids": [org_task.id], "mode": "apply"}},
                {"module": "refresh_cache", "name": "刷缓存", "enabled": True, "config": {"account_ids": [acc.id]}},
                {"module": "strm_generate", "name": "生成STRM", "enabled": True, "config": {}},
            ]
        ),
    )
    db_session.add(wf)
    db_session.commit()

    run_ok = wf_engine.run_workflow(db_session, wf, trigger_source="manual")
    assert run_ok.status == "success", run_ok.summary
    assert [st.status for st in run_ok.steps] == ["success", "success", "success"]
    assert scan_state["kwargs"].get("allow_static_path_rescan") is True
    assert scan_state["kwargs"].get("savepath") == "/媒体库/电影"

    # 验收 4：scanned_dirs == 0 时，refresh_cache 绝不假成功
    scan_state["dirs"] = 0
    scan_state["items"] = 0
    run_fail = wf_engine.run_workflow(db_session, wf, trigger_source="manual")
    assert run_fail.status == "failed"
    assert run_fail.steps[1].status == "failed"
    assert "扫描目录数为 0" in (run_fail.steps[1].message or "")


def test_l1_l2_l3_playback_logs_and_nginx_route_c(db_session):
    """L1/L2/L3 + F-054 路线 C：UA 补全、link_ms/stream_ms 严格拆分、Nginx 零缓冲配置校验。"""
    entries = [
        json.dumps(
            {
                "ts": "2026-11-27T19:30:00+08:00",
                "method": "GET",
                "uri": "/dl/quark/Movies/Dune.2024.mkv",
                "status": 206,
                "request_time": 97.945,
                "upstream_connect_time": "0.002",
                "upstream_header_time": "0.145",
                "upstream_response_time": "97.945",
                "remote_addr": "192.168.1.10",
                "user_agent": "Lavf/59.27.100",
                "bytes": 1073741824,
            }
        ),
        # L1: 同一秒成对请求 UA 为空，应自动回填 Lavf/59.27.100
        json.dumps(
            {
                "ts": "2026-11-27T19:30:00+08:00",
                "method": "GET",
                "uri": "/dl/quark/Movies/Dune.2024.mkv",
                "status": 206,
                "request_time": 12.500,
                "upstream_connect_time": "0.001",
                "upstream_header_time": "0.120",
                "upstream_response_time": "12.500",
                "remote_addr": "192.168.1.10",
                "user_agent": "",
                "bytes": 67108864,
            }
        ),
        # L2 兼容旧格式日志（缺 upstream_header_time 但 bytes > 64KB）
        json.dumps(
            {
                "ts": "2026-11-27T19:30:05+08:00",
                "uri": "/dl/quark/Movies/Dune.2024.mkv",
                "status": 206,
                "request_time": 50.0,
                "upstream_connect_time": "0.002",
                "upstream_response_time": "50.0",
                "remote_addr": "192.168.1.10",
                "user_agent": "-",
                "bytes": 524288000,
            }
        ),
    ]
    res = playback_collector.ingest_playback_entries(db_session, entries)
    db_session.commit()
    assert res["ingested"] == 3

    listed = playback_records.list_playback_records(db_session, page=1, page_size=10)["items"]
    assert all(r.user_agent == "Lavf/59.27.100" for r in listed)
    # link_ms 全部为真实换链毫秒级（< 500ms），绝不被 97,945ms 正片下载污染
    assert all(int(r.link_ms or 0) < 500 for r in listed)
    assert any(int(r.stream_ms or 0) >= 90000 for r in listed)

    stats = playback_records.get_playback_stats(db_session, hours=24, top_n=10)
    assert stats["avg_ms"]["link"] < 500
    assert stats["hot_items"][0]["avg_ms"] < 500
    assert stats["by_client"].get("FFmpeg/Lavf") == 3

    # F-054 路线 C: 校验 Nginx 配置包含零缓冲与长连接复用（v2.33.0 切换至 python_backend）
    nginx_conf = (Path(__file__).resolve().parents[2] / "default").read_text(encoding="utf-8")
    for directive in (
        "upstream python_backend",
        "keepalive 32",
        "proxy_buffering off",
        "proxy_request_buffering off",
        "proxy_max_temp_file_size 0",
        "sendfile on",
        "tcp_nopush on",
        "upstream_header_time",
    ):
        assert directive in nginx_conf, f"missing nginx directive: {directive}"
