"""v2.46.0 回归测试：插件扩展中心二期（6 大业务场景分类 + organize / schedule 触发器 + AI 智能识别 + 调度日历）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.permissions import PLUGIN_READ, PLUGIN_WRITE
from app.db.session import get_db
from app.extensions.runtime.plugin_registry import PluginRegistry
from app.main import app
from app.services import plugin_hub, plugin_triggers, plugins as plugins_service
from app.services.scheduler_calendar import build_scheduler_calendar


def _make_admin_client(db_session) -> TestClient:
    cur = CurrentUser(
        user=SimpleNamespace(id=1, username="admin_v2460", is_active=True),
        roles=["admin"],
        permissions={PLUGIN_READ, PLUGIN_WRITE},
    )
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = lambda: cur
    return TestClient(app)


def test_v2460_cron_validation_and_ai_kind_inference():
    assert plugin_triggers.validate_cron_expression("30 8 * * *") == "30 8 * * *"
    assert plugin_triggers.validate_cron_expression("  0   */6   *   *   * ") == "0 */6 * * *"
    for bad in ("", "30 8 * *", "0 0 8 * * *", "99 8 * * *", "not a cron"):
        with pytest.raises(ApiError) as exc_info:
            plugin_triggers.validate_cron_expression(bad)
        assert exc_info.value.code == "PLUGIN_CRON_INVALID"

    assert plugin_hub._infer_ai_plugin_kind("每天早上8点定时向某网站发送签到请求") == "schedule"
    assert plugin_hub._infer_ai_plugin_kind("监控整理入库后把片名同步到 Notion 账本") == "organize"
    assert plugin_hub._infer_ai_plugin_kind("跨盘同步完成后调用 n8n webhook") == "sync"
    assert plugin_hub._infer_ai_plugin_kind("追剧转存完成后发一条 Discord 卡片通知") == "cas"


def test_v2460_market_catalog_all_kinds_and_six_categories(db_session):
    catalog = plugin_hub.fetch_market_catalog(db_session, kind="all")
    assert catalog["kind"] == "all"
    items = catalog["items"]
    kinds = {it["kind"] for it in items}
    assert {"cas", "sync", "organize", "schedule"}.issubset(kinds)
    for it in items:
        assert it["category"] in plugin_triggers.PLUGIN_CATEGORIES


def test_v2460_organize_and_schedule_plugins_lifecycle_and_isolation(db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))

    # 1) 安装一个 organize 插件与一个 schedule 插件
    org_code = '''"""测试整理入库插件。"""
from __future__ import annotations

class DemoOrganizeHook:
    plugin_name = "demo_organize_hook"
    plugin_version = "1.0.0"
    plugin_trigger = "organize"
    plugin_category = "账本与记录"
    default_config = {
        "marker": "default",  # 标记
    }
    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.marker = str(kwargs.get("marker") or "")
        if self.marker:
            self.is_active = True

    def run(self, task, **kwargs):
        task["touched_by"] = self.marker
        return task
'''
    sched_code = '''"""测试独立定时插件。"""
from __future__ import annotations

class DemoScheduleJob:
    plugin_name = "demo_schedule_job"
    plugin_version = "1.0.0"
    plugin_trigger = "schedule"
    plugin_category = "定时与签到"
    default_cron = "15 9 * * *"
    default_config = {
        "cron": "15 9 * * *",  # 定时表达式
        "label": "checkin",  # 标签
    }
    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.label = str(kwargs.get("label") or "")
        if self.label:
            self.is_active = True

    def run(self, context=None, **kwargs):
        return {"ran": True, "label": self.label, "by": (context or {}).get("triggered_by")}
'''
    org_row = plugin_hub.install_plugin_code(
        db_session, kind="organize", filename="demo_organize_hook.py", code=org_code, overwrite=True
    )
    sched_row = plugin_hub.install_plugin_code(
        db_session, kind="schedule", filename="demo_schedule_job.py", code=sched_code, overwrite=True
    )
    # 默认禁用，开启两个插件
    plugins_service.update_plugin(db_session, org_row.plugin_key, enabled=True, config={"marker": "ok-org"})
    plugins_service.update_plugin(db_session, sched_row.plugin_key, enabled=True, config={"cron": "20 9 * * *", "label": "ok-sched"})
    db_session.commit()

    # 2) PluginRegistry 默认 load_active_plugins(trigger_type="cas") 严禁混入 organize/schedule 插件
    cas_loaded = PluginRegistry(db_session).load_active_plugins()
    cas_keys = {item["definition"]["plugin_key"] for item in cas_loaded}
    assert "demo_organize_hook" not in cas_keys
    assert "demo_schedule_job" not in cas_keys

    # 3) dispatch_organize_plugins 精准触发 organize 插件
    org_res = plugin_triggers.dispatch_organize_plugins(
        {"event": "organize_done", "applied_count": 2, "items": [{"title": "庆余年"}]},
        db=db_session,
    )
    assert org_res["ran"] == 1 and org_res["ok"] == 1 and org_res["failed"] == 0

    # 4) list_scheduled_plugin_jobs 与 scheduler_calendar 均能看到独立定时插件
    sched_jobs = plugin_triggers.list_scheduled_plugin_jobs(db_session)
    assert any(j["plugin_key"] == "demo_schedule_job" and j["cron"] == "20 9 * * *" for j in sched_jobs)
    cal = build_scheduler_calendar(db_session, hours=24)
    assert any(j["id"] == "plugin_schedule:demo_schedule_job" for j in cal.get("jobs") or [])

    # 5) API 路由验证：GET /api/plugins 返回 category/trigger_type/cron；POST /run 仅放行 schedule 插件；非法 cron 拦 400
    client = _make_admin_client(db_session)
    try:
        resp_list = client.get("/api/plugins")
        assert resp_list.status_code == 200
        by_key = {p["plugin_key"]: p for p in resp_list.json()}
        assert by_key["demo_organize_hook"]["trigger_type"] == "organize"
        assert by_key["demo_organize_hook"]["category"] == "账本与记录"
        assert by_key["demo_schedule_job"]["trigger_type"] == "schedule"
        assert by_key["demo_schedule_job"]["category"] == "定时与签到"
        assert by_key["demo_schedule_job"]["cron"] == "20 9 * * *"

        # 立即运行 schedule 插件成功
        resp_run = client.post("/api/plugins/demo_schedule_job/run")
        assert resp_run.status_code == 200, resp_run.text
        run_body = resp_run.json()
        assert run_body["ok"] is True
        assert run_body["output"]["label"] == "ok-sched"
        assert run_body["output"]["by"] == "manual"

        # 对非 schedule 插件调 /run 返回 400 PLUGIN_NOT_SCHEDULED
        resp_bad_run = client.post("/api/plugins/demo_organize_hook/run")
        assert resp_bad_run.status_code == 400

        # 非法 cron 返回 400 PLUGIN_CRON_INVALID
        resp_bad_cron = client.patch("/api/plugins/demo_schedule_job", json={"config": {"cron": "bad cron"}})
        assert resp_bad_cron.status_code == 400

        # 4 种模板下载接口均返回 200
        for k in ("cas", "sync", "organize", "schedule"):
            r_tpl = client.get(f"/api/plugins/template?kind={k}")
            assert r_tpl.status_code == 200
    finally:
        app.dependency_overrides.clear()
