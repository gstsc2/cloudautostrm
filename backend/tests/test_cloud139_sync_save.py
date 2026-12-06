"""移动云盘（Cloud139）同步转存防误调 /hcy/task/get 回归测试。"""

from __future__ import annotations

import json

import pytest

from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.adapters.uc_adapter import UCAdapter
from app.extensions.runtime.drama_executor import DramaPlanItem, DramaTaskExecutor
from app.extensions.runtime.execution_log import ExecutionLog


def test_cloud139_save_file_returns_empty_task_id_and_outer_task_id(monkeypatch):
    ad = Cloud139Adapter(cookie="authorization=Basic dGVzdA==", no_login=True)
    ad._phone = "13800138000"

    monkeypatch.setattr(ad, "snapshot_dest_dir_items", lambda catalog_id, max_items=1000: {})
    monkeypatch.setattr(
        ad,
        "_share_kd_post",
        lambda path, body: {"taskID": "outer-batch-998877"},
    )
    monkeypatch.setattr(
        ad,
        "align_saved_fids_from_dir",
        lambda target_catalog_id, file_names, **kw: ["fid-saved-1"],
    )

    fid_token = json.dumps({"path": "/share/ep01.mp4", "dir": 0})
    ret = ad.save_file(
        ["/share/ep01.mp4"],
        [fid_token],
        "/影视/测试剧",
        "link-abc",
        json.dumps({"passwd": ""}),
        file_names=["ep01.mp4"],
    )
    assert ret["code"] == 0
    data = ret["data"]
    assert data["_sync"] is True
    assert data["task_id"] == ""
    assert data["outer_task_id"] == "outer-batch-998877"
    assert data["save_as_top_fids"] == ["fid-saved-1"]


def test_drama_executor_skips_query_task_when_sync_save_even_with_task_id():
    class _SyncSaveWithLegacyTaskIdAdapter:
        DRIVE_TYPE = "cloud139"

        def __init__(self):
            self.query_calls: list[str] = []

        def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=None):
            return {
                "code": 0,
                "status": 200,
                "data": {
                    "_sync": True,
                    "task_id": "outer-legacy-id",
                    "save_as_top_fids": ["saved-139-1"],
                },
            }

        def query_task(self, job_id: str):
            self.query_calls.append(job_id)
            raise AssertionError("sync save must not call query_task")

    ad = _SyncSaveWithLegacyTaskIdAdapter()
    exe = DramaTaskExecutor(
        adapter=ad,
        task_data={"taskname": "139同步转存", "savepath": "/影视/测试"},
        log=ExecutionLog(),
    )
    plan = [
        DramaPlanItem(
            fid="src-1",
            fid_token="tok-1",
            origin_name="ep01.mp4",
            target_name="测试.S01E01.mp4",
        )
    ]
    saved = exe._save_with_saved_fids(
        pwd_id="pwd1",
        stoken="st1",
        dest_root_fid="/影视/测试",
        plan=plan,
    )
    assert saved == ["saved-139-1"]
    assert ad.query_calls == []


def test_drama_executor_still_calls_query_task_for_async_save():
    class _AsyncSaveAdapter:
        DRIVE_TYPE = "quark"

        def __init__(self):
            self.query_calls: list[str] = []

        def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=None):
            return {
                "code": 0,
                "status": 200,
                "data": {"task_id": "async-job-1"},
            }

        def query_task(self, job_id: str):
            self.query_calls.append(job_id)
            return {
                "code": 0,
                "status": 200,
                "data": {
                    "status": 2,
                    "save_as": {"save_as_top_fids": ["async-saved-1"]},
                },
            }

    ad = _AsyncSaveAdapter()
    exe = DramaTaskExecutor(
        adapter=ad,
        task_data={"taskname": "异步转存", "savepath": "/影视/测试"},
        log=ExecutionLog(),
    )
    plan = [
        DramaPlanItem(
            fid="src-1",
            fid_token="tok-1",
            origin_name="ep01.mp4",
            target_name="测试.S01E01.mp4",
        )
    ]
    saved = exe._save_with_saved_fids(
        pwd_id="pwd1",
        stoken="st1",
        dest_root_fid="dest-1",
        plan=plan,
    )
    assert saved == ["async-saved-1"]
    assert ad.query_calls == ["async-job-1"]


def test_cloud139_query_task_remains_fail_closed_on_errors(monkeypatch):
    ad = Cloud139Adapter(cookie="authorization=Basic dGVzdA==", no_login=True)

    # 1) _personal_kd_post 抛错（例如 系统服务调用错误(00010014)）必须返回 code=1, status=3
    monkeypatch.setattr(
        ad,
        "_personal_kd_post",
        lambda path, body, sign_catalog_id="/": (_ for _ in ()).throw(
            RuntimeError("系统服务调用错误(00010014)")
        ),
    )
    res_err = ad.query_task("real-hcy-task-1")
    assert res_err["code"] == 1
    assert res_err["data"]["status"] == 3
    assert "00010014" in res_err["message"]

    # 2) 响应缺少 status 字段同样 fail-closed
    monkeypatch.setattr(ad, "_personal_kd_post", lambda path, body, sign_catalog_id="/": {})
    res_missing = ad.query_task("real-hcy-task-2")
    assert res_missing["code"] == 1
    assert res_missing["data"]["status"] == 3


def test_quark_query_task_short_circuits_synthetic_sync_id(monkeypatch):
    ad = QuarkAdapter(cookie="test=1", no_login=True)
    monkeypatch.setattr(
        ad,
        "_send_request",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("synthetic quark_sync_ must not hit network")),
    )
    res = ad.query_task("quark_sync_1733480000000")
    assert res["code"] == 0
    assert res["status"] == 200
    assert res["data"]["status"] == 2


def test_uc_query_task_short_circuits_synthetic_sync_id(monkeypatch):
    ad = UCAdapter(cookie="test=1", no_login=True)
    monkeypatch.setattr(
        ad,
        "_send_request",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("synthetic uc_sync_ must not hit network")),
    )
    res = ad.query_task("uc_sync_1733480000000")
    assert res["code"] == 0
    assert res["status"] == 200
    assert res["data"]["status"] == 2
