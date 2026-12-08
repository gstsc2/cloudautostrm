"""v2.20.0 完整交付单（12 条）针对性回归测试：Q1/Q2/Q3/Q4/Q5/Q6 + R2-136/R2-137/R2-138/R2-139/R2-131。"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
import requests

from app.api.routes.credentials import CredentialCleanupLegacyIn, post_cleanup_legacy_credentials
from app.api.routes.dl2 import get_dl2_health, get_dl2_stats
from app.api.routes.sync_tasks import post_netdisk_browse
from app.core.error_catalog import lookup_error
from app.core.errors import ApiError
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.runtime.drama_executor import DramaTaskExecutor
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.models.task import Task
from app.schemas.task_browse import DriveBrowseIn
from app.services import dl2_redirect
from app.services.library_repair.service import apply_library_repair
from app.services.task_transfer_plan import plan_drama_task_transfer


def _make_response(status_code: int = 200, payload: dict | None = None, headers: dict | None = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    if headers:
        resp.headers.update(headers)
    return resp


# ==================== Stage A: Q1 / Q2 / Q4 / Q6 ====================


def test_q1_q4_quark_retry_timeout_and_env_logging(monkeypatch, caplog):
    adapter = QuarkAdapter(cookie="__puus=test", no_login=True)
    monkeypatch.setattr(adapter, "_throttle_request", lambda: None)
    monkeypatch.setattr(QuarkAdapter, "RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setenv("QUARK_HTTP_TIMEOUT_LS", "5")
    monkeypatch.setenv("QUARK_HTTP_TIMEOUT", "12")

    calls: list[dict] = []

    def _boom(method, url, **kwargs):
        calls.append({"method": method, "url": url, "timeout": kwargs.get("timeout")})
        raise requests.Timeout("simulated read timeout")

    monkeypatch.setattr(adapter._session, "request", _boom)

    with caplog.at_level(logging.INFO):
        with pytest.raises(requests.Timeout):
            adapter.ls_dir("0")

    # 1 次首试 + 3 次退避重试 = 4 次调用，绝不返回伪造的 "request error"
    assert len(calls) == 4
    assert all(c["timeout"] == 5.0 for c in calls)
    assert any("timeout=5" in rec.message for rec in caplog.records)


def test_q1_q2_quark_error_code_translation_and_retry_rules(monkeypatch):
    adapter = QuarkAdapter(cookie="__puus=test", no_login=True)
    monkeypatch.setattr(adapter, "_throttle_request", lambda: None)
    monkeypatch.setattr(QuarkAdapter, "RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))

    # 1) Q2 码表映射
    assert QuarkAdapter._clean_message({"code": 410004, "message": "exists"}, "") == "文件已存在"
    assert QuarkAdapter._clean_message({"code": 410031, "message": "share expired"}, "") == "分享已取消或过期"
    assert "bad:name.mkv" in QuarkAdapter._clean_message(
        {"code": 410048, "message": "invalid char"}, "", origin_name="bad:name.mkv"
    )
    assert QuarkAdapter._clean_message({"code": 31001, "message": "no space"}, "") == "空间不足"
    assert QuarkAdapter._clean_message({"code": 410013, "message": "risk"}, "") == "触发风控，请稍后重试"
    assert QuarkAdapter._clean_message({"code": 410001, "message": "bad param"}, "") == "参数错误"
    other = QuarkAdapter._clean_message({"code": 99999, "message": "mystery error"}, "")
    assert "mystery error" in other and "quark_code=99999" in other

    # 2) 410031 属确定性错误：不重试
    cnt_410031 = 0

    def _resp_410031(*args, **kwargs):
        nonlocal cnt_410031
        cnt_410031 += 1
        return _make_response(200, {"status": 200, "code": 410031, "message": "share canceled"})

    monkeypatch.setattr(adapter._session, "request", _resp_410031)
    r = adapter.get_stoken("aiUB73uAbMNb")
    assert cnt_410031 == 1
    assert r["message"] == "分享已取消或过期"

    # 3) 410013 风控码：退避重试后成功
    cnt_410013 = 0

    def _resp_410013(*args, **kwargs):
        nonlocal cnt_410013
        cnt_410013 += 1
        if cnt_410013 < 3:
            return _make_response(200, {"status": 200, "code": 410013, "message": "too fast"})
        return _make_response(200, {"status": 200, "code": 0, "data": {"stoken": "ok_tok"}})

    monkeypatch.setattr(adapter._session, "request", _resp_410013)
    r2 = adapter.get_stoken("ok_id")
    assert cnt_410013 == 3
    assert r2["code"] == 0


def test_q6_quark_tv_401_auto_refresh_once_then_stop(monkeypatch):
    adapter = QuarkAdapter(
        cookie="",
        config={"refresh_token": "rt_old", "device_id": "dev1", "access_token": "at_old"},
        no_login=True,
    )
    monkeypatch.setattr(adapter, "_throttle_request", lambda: None)

    refresh_calls = 0

    def _fake_exchange(*, device_id: str, value: str, is_refresh: bool, **_kw):
        nonlocal refresh_calls
        refresh_calls += 1
        assert is_refresh is True
        return {"access_token": "at_new", "refresh_token": "rt_new"}

    monkeypatch.setattr(QuarkAdapter, "_tv_exchange_token", classmethod(lambda cls, **kw: _fake_exchange(**kw)))

    req_calls = 0

    def _first_401_then_ok(method, url, **kwargs):
        nonlocal req_calls
        req_calls += 1
        if req_calls == 1:
            return _make_response(401, {"status": 401, "code": 401, "message": "unauthorized"})
        return _make_response(200, {"status": 200, "code": 0, "data": {"list": []}, "metadata": {"_total": 0}})

    monkeypatch.setattr(adapter._session, "request", _first_401_then_ok)
    res = adapter.ls_dir("0")
    assert res["code"] == 0
    assert refresh_calls == 1
    assert req_calls == 2
    assert adapter.access_token == "at_new"

    # 第二次仍 401 → 抛 "TV 令牌已失效，请重新扫码"，不循环
    req_calls_2 = 0

    def _always_401(method, url, **kwargs):
        nonlocal req_calls_2
        req_calls_2 += 1
        return _make_response(401, {"status": 401, "code": 401, "message": "unauthorized"})

    monkeypatch.setattr(adapter._session, "request", _always_401)
    with pytest.raises(RuntimeError, match="TV 令牌已失效，请重新扫码"):
        adapter.ls_dir("0")
    assert req_calls_2 == 2
    assert adapter.last_init_error == "TV 令牌已失效，请重新扫码"


# ==================== Stage B: Q3 / Q5 ====================


def test_q5_quark_ls_dir_risk_file_parsing_and_plan_log(db_session, monkeypatch):
    adapter = QuarkAdapter(cookie="__puus=test", no_login=True)
    monkeypatch.setattr(adapter, "_throttle_request", lambda: None)

    def _ls_with_risk(method, url, **kwargs):
        return _make_response(
            200,
            {
                "status": 200,
                "code": 0,
                "risk_file_name": ["违禁片1.mkv", "违禁片2.mkv"],
                "data": {"list": [{"fid": "f1", "file_name": "正常片.mkv", "dir": False, "size": 100}]},
                "metadata": {"_total": 1},
            },
        )

    monkeypatch.setattr(adapter._session, "request", _ls_with_risk)
    ls = adapter.ls_dir("0")
    assert ls["data"]["risk_file_count"] == 2

    # 预演触发 Q5 reason + monitor_organize partial 操作日志
    task = Task(
        task_uid="uid_q5",
        task_type="drama",
        taskname="风控测试剧",
        shareurl="https://pan.quark.cn/s/abc123456789",
        savepath="/转存目录/q5",
        account_name="quark_q5",
        enabled=True,
    )
    db_session.add(task)
    db_session.commit()

    class _FakeQ5Adapter:
        def extract_url(self, url):
            return ("abc123456789", "", "0", [])

        def get_stoken(self, pwd_id, passcode=""):
            return {"code": 0, "data": {"stoken": "st"}}

        def get_detail(self, pwd_id, stoken, pdir_fid):
            return {
                "code": 0,
                "data": {
                    "risk_file_count": 3,
                    "list": [{"fid": "v1", "file_name": "S01E01.mkv", "dir": False, "size": 1024}],
                },
            }

        def get_account_config(self):
            return {"total_space": 10 * 1024**3, "used_space": 1 * 1024**3}

    res = plan_drama_task_transfer(db_session, task, adapter_override=_FakeQ5Adapter(), dest_file_names_override=[])
    assert res["ok"] is True
    assert res["risk_file_count"] == 3
    assert "风控文件 3 个已跳过" in res.get("reason", "")

    op = (
        db_session.query(OperationLog)
        .filter(OperationLog.module == "monitor_organize", OperationLog.status == "partial")
        .order_by(OperationLog.id.desc())
        .first()
    )
    assert op is not None
    assert "风控文件 3 个已跳过" in (op.summary or "")


def test_q3_plan_insufficient_space_and_executor_partial_degradation(db_session):
    task = Task(
        task_uid="uid_q3",
        task_type="drama",
        taskname="空间不足测试",
        shareurl="https://pan.quark.cn/s/xyz123456789",
        savepath="/转存目录/q3",
        account_name="quark_q3",
        enabled=True,
    )
    db_session.add(task)
    db_session.commit()

    # 1) 预演阶段：计划 100 MiB * 1.05 = 105 MiB > 剩余 102 MiB → ok=False, reason="insufficient_space"
    class _TightSpaceAdapter:
        def extract_url(self, url):
            return ("xyz123456789", "", "0", [])

        def get_stoken(self, pwd_id, passcode=""):
            return {"code": 0, "data": {"stoken": "st"}}

        def get_detail(self, pwd_id, stoken, pdir_fid):
            return {
                "code": 0,
                "data": {"list": [{"fid": "v1", "file_name": "S01E01.mkv", "dir": False, "size": 100 * 1024 * 1024}]},
            }

        def get_account_config(self):
            return {"total_space": 200 * 1024 * 1024, "used_space": 98 * 1024 * 1024}

    plan_res = plan_drama_task_transfer(db_session, task, adapter_override=_TightSpaceAdapter(), dest_file_names_override=[])
    assert plan_res["ok"] is False
    assert plan_res["reason"] == "insufficient_space"
    assert "剩余" in plan_res["message"] and "含 5% 余量" in plan_res["message"]

    # 2) 执行阶段：第二批命中 31001 → 不重试，partial_reason="quota_exhausted"，保留第一批并列 missing_episodes
    save_calls = 0

    class _QuotaHitAdapter:
        DRIVE_TYPE = "quark"
        savepath_fid = {"/": "0"}

        def extract_url(self, url):
            return ("xyz123456789", "", "0", [])

        def get_stoken(self, pwd_id, passcode=""):
            return {"status": 200, "code": 0, "data": {"stoken": "st"}}

        def get_fids(self, paths):
            return [{"file_path": paths[0], "fid": "dest_1"}]

        def ls_dir(self, pdir_fid, max_items=0):
            return {"status": 200, "code": 0, "data": {"list": []}}

        def get_detail(self, pwd_id, stoken, pdir_fid):
            # 101 个文件触发两批（100 + 1）
            items = [
                {"fid": f"f{i}", "share_fid_token": f"t{i}", "file_name": f"Show.S01E{i:03d}.mkv", "dir": False, "size": 10}
                for i in range(1, 102)
            ]
            return {"status": 200, "code": 0, "data": {"list": items}}

        def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=None):
            nonlocal save_calls
            save_calls += 1
            if save_calls == 1:
                return {
                    "status": 200,
                    "code": 0,
                    "data": {"_sync": True, "save_as_top_fids": [f"saved_{i}" for i in range(len(fid_list))]},
                }
            return {"status": 200, "code": 31001, "message": "空间不足"}

    executor = DramaTaskExecutor(
        adapter=_QuotaHitAdapter(),
        task_data={
            "taskname": "空间不足测试",
            "shareurl": "https://pan.quark.cn/s/xyz123456789",
            "savepath": "/转存目录/q3",
            "schedule_prechecked": True,
        },
    )
    tree = executor.execute()
    assert save_calls == 2
    assert getattr(tree, "_partial_reason") == "quota_exhausted"
    assert executor.transfer_count == 100
    assert getattr(tree, "_missing_episodes") == ["Show.S01E101.mkv"]


# ==================== Stage C: R2-139 / R2-131 / R2-137 / R2-138 ====================


def test_r2139_cleanup_legacy_dry_run_does_not_mutate_db(db_session):
    raw_cfg = json.dumps({"username": "u1", "password": "plain_password", "SSON": "real_sson"}, ensure_ascii=False)
    acc = DriveAccount(
        name="r2139_acc",
        drive_type="cloud189",
        cookie="SSON=real_sson",
        config_json=raw_cfg,
        enabled=True,
    )
    db_session.add(acc)
    db_session.commit()

    fake_req = SimpleNamespace(headers={"user-agent": "pytest"}, client=SimpleNamespace(host="127.0.0.1"))
    fake_user = SimpleNamespace(user=SimpleNamespace(id=1))

    # 1) dry_run=True：不改库
    res_dry = post_cleanup_legacy_credentials(
        request=fake_req,
        payload=CredentialCleanupLegacyIn(dry_run=True),
        dry_run=None,
        current=fake_user,
        db=db_session,
    )
    assert res_dry["ok"] is True
    assert res_dry["dry_run"] is True
    assert res_dry["cleaned_accounts"] == 1
    db_session.expire_all()
    acc_after_dry = db_session.get(DriveAccount, acc.id)
    assert "plain_password" in str(acc_after_dry.config_json or "")

    # 2) dry_run=False：真正落库清理
    res_real = post_cleanup_legacy_credentials(
        request=fake_req,
        payload=CredentialCleanupLegacyIn(dry_run=False),
        dry_run=None,
        current=fake_user,
        db=db_session,
    )
    assert res_real["dry_run"] is False
    assert res_real["cleaned_accounts"] == 1
    db_session.expire_all()
    acc_after_real = db_session.get(DriveAccount, acc.id)
    assert "plain_password" not in str(acc_after_real.config_json or "")


def test_r2131_library_repair_dry_run_planned_and_unchanged(db_session):
    class _DummyAdapter:
        pass

    actionable_items = [
        {"src_fid": f"f{i}", "src_path": f"/媒体库/raw/ep{i}.mkv", "dst_path": f"/媒体库/剧/Season 01/ep{i}.mkv", "action": "move"}
        for i in range(1, 12)
    ]
    res1 = apply_library_repair(
        db_session,
        items=actionable_items,
        root="/媒体库",
        dry_run=True,
        adapter_override=_DummyAdapter(),
    )
    assert res1["ok"] is True
    assert res1["dry_run"] is True
    assert res1["planned"] == 11
    assert res1["unchanged"] == 0
    assert res1["skipped"] == 0
    assert res1["failed"] == 0

    same_items = [
        {"src_fid": f"s{i}", "src_path": f"/媒体库/剧/S01E{i:02d}.mkv", "dst_path": f"/媒体库/剧/S01E{i:02d}.mkv", "action": "same"}
        for i in range(1, 12)
    ]
    res2 = apply_library_repair(
        db_session,
        items=same_items,
        root="/媒体库",
        dry_run=True,
        adapter_override=_DummyAdapter(),
    )
    assert res2["planned"] == 0
    assert res2["unchanged"] == 11
    assert res2["skipped"] == 0


def test_r2137_netdisk_browse_requires_shareurl(db_session):
    fake_user = SimpleNamespace(user=SimpleNamespace(id=1))
    with pytest.raises(ApiError) as exc_info:
        post_netdisk_browse(
            DriveBrowseIn(dir_path="/媒体库", account_name="天翼账号"),
            current=fake_user,
            db=db_session,
        )
    assert exc_info.value.http_status == 400
    assert exc_info.value.code == "SYNC_BROWSE_REQUIRES_SHARE"
    assert "/api/drive-accounts/{id}/files?path=" in exc_info.value.message
    cat = lookup_error("SYNC_BROWSE_REQUIRES_SHARE")
    assert "drive-accounts" in cat["hint"]


def test_r2138_dl2_stats_p50_p95_ring_buffer():
    dl2_redirect.dl2_stats.reset()

    # 0 样本：返回 None（JSON null），不是 0.0
    s0 = get_dl2_stats()
    assert s0["p50_ms"] is None
    assert s0["p95_ms"] is None

    # 仅错误样本不污染 p50/p95
    dl2_redirect.dl2_stats.record_error(drive="quark", code="DL2_DRIVE_NOT_REDIRECTABLE", elapsed_ms=0.1)
    s_err = get_dl2_stats()
    assert s_err["p50_ms"] is None
    assert s_err["p95_ms"] is None

    # 1 样本：两者均取该样本值
    dl2_redirect.dl2_stats.record_success(drive="189", cache_hit=False, elapsed_ms=42.5)
    s1 = get_dl2_stats()
    assert s1["p50_ms"] == 42.5
    assert s1["p95_ms"] == 42.5

    # 超过 200 条环形淘汰，保留最近 200 条
    for i in range(1, 251):
        dl2_redirect.dl2_stats.record_success(drive="189", cache_hit=True, elapsed_ms=float(i))
    s2 = get_dl2_stats()
    assert s2["sample_count"] == 200
    assert s2["p50_ms"] is not None and s2["p50_ms"] > 100.0
    assert s2["p95_ms"] is not None and s2["p95_ms"] >= s2["p50_ms"]


# ==================== Stage D: R2-136 S1 冷启动优化 ====================


def test_r2136_dl2_cdn_location_adapter_cache_ttl_and_health_warmup(db_session, monkeypatch):
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl2_redirect.dl2_stats.reset()
    monkeypatch.delenv("DL2_CACHE_TTL", raising=False)
    assert dl2_redirect.get_dl2_cache_ttl() == 1800

    acc = DriveAccount(
        name="189_warm_acc",
        drive_type="cloud189",
        cookie="SSON=test",
        config_json=json.dumps({"lsdir_cache_path": "/媒体库"}, ensure_ascii=False),
        enabled=True,
        is_default=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()

    init_count = 0

    class _Fake189Adapter:
        def __init__(self):
            self.is_active = False

        def init(self):
            nonlocal init_count
            init_count += 1
            self.is_active = True
            return True

        def resolve_download_by_path(self, path, user_agent=""):
            return {"url": "https://download.cloud.189.cn/hop1?x=1", "fid": "fid189"}

    monkeypatch.setattr(
        dl2_redirect.AdapterFactory,
        "create_adapter",
        staticmethod(lambda *args, **kwargs: _Fake189Adapter()),
    )

    # 1) /api/dl2/health 预热 adapter 缓存
    health = get_dl2_health(db=db_session)
    assert health["ok"] is True
    assert health["cache_ttl"] == 1800
    assert health["adapter_cache_size"] == 1
    assert init_count == 1

    # 2) 解析直链复用已缓存 adapter（init_count 不再增加）并经 _HOP_SESSION 读一次 302 Location 拿最终 CDN 地址
    monkeypatch.setattr(
        dl2_redirect._HOP_SESSION,
        "get",
        lambda url, **kw: _make_response(302, headers={"Location": "https://m189.ctyunxs.cn/final.mkv?sig=abc"}),
    )
    link = dl2_redirect.resolve_direct_link(db_session, "189", "剧/S01E01.mkv")
    assert init_count == 1
    assert link.url == "https://m189.ctyunxs.cn/final.mkv?sig=abc"

    # 3) Location 探测失败时安全退回原 URL
    def _fail_get(url, **kw):
        raise requests.Timeout("hop timeout")

    monkeypatch.setattr(dl2_redirect._HOP_SESSION, "get", _fail_get)
    link2 = dl2_redirect.resolve_direct_link(db_session, "189", "剧/S01E02.mkv")
    assert link2.url == "https://download.cloud.189.cn/hop1?x=1"
