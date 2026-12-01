"""工作流编排引擎全链路测试：CRUD、循环防呆、多步串行与失败策略、drama_hook、Webhook 脱敏与触发。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.main import app as fastapi_app
from app.services.workflows import engine, modules


def _make_client(db_session):
    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="tester", is_active=True),
            roles={"admin"},
            permissions={TASK_READ, TASK_WRITE, TASK_RUN},
        )

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = _override_user
    return TestClient(fastapi_app)


def test_workflow_crud_validation_and_cycle_guard(db_session):
    client = _make_client(db_session)
    try:
        mods = client.get("/api/workflows/modules")
        assert mods.status_code == 200
        keys = {m["key"] for m in mods.json()}
        assert {"drama_tasks", "monitor_organize", "strm_scrape", "media_refresh", "notify"} <= keys

        # 1) drama_hook + drama_tasks 必须被循环防呆拦住
        bad_cycle = client.post(
            "/api/workflows",
            json={
                "name": "非法循环工作流",
                "trigger_type": "drama_hook",
                "steps": [{"module": "drama_tasks", "enabled": True, "config": {}}],
            },
        )
        assert bad_cycle.status_code == 400
        assert bad_cycle.json()["code"] == "WORKFLOW_HOOK_CYCLE"

        # 2) cron 缺少表达式被拦住（且 steps 为空被 422 拦住）
        bad_cron = client.post(
            "/api/workflows",
            json={
                "name": "缺 cron",
                "trigger_type": "cron",
                "steps": [{"module": "notify", "enabled": True, "config": {}}],
            },
        )
        assert bad_cron.status_code == 400

        # 3) 合法创建 + 更新 + 删除
        created = client.post(
            "/api/workflows",
            json={
                "name": "全链路入库",
                "trigger_type": "cron",
                "crontab": "0 */2 * * *",
                "steps": [
                    {"module": "monitor_organize", "name": "整理", "enabled": True, "config": {"mode": "plan"}},
                    {"module": "media_refresh", "name": "刷库", "enabled": True, "config": {}},
                ],
            },
        )
        assert created.status_code == 200, created.text
        wf_id = created.json()["id"]
        assert len(created.json()["steps"]) == 2

        upd = client.put(f"/api/workflows/{wf_id}", json={"enabled": False})
        assert upd.status_code == 200
        assert upd.json()["enabled"] is False

        deleted = client.delete(f"/api/workflows/{wf_id}")
        assert deleted.status_code == 200
    finally:
        fastapi_app.dependency_overrides.clear()


def test_workflow_execution_failure_policies_drama_hook_and_webhook(db_session, monkeypatch):
    calls: list[tuple[str, list[str]]] = []

    def _fake_organize(db, cfg, ctx):
        ctx["changed_dirs"] = ["/媒体库/电视剧/庆余年"]
        calls.append(("monitor_organize", list(ctx["changed_dirs"])))
        return {"ok": True, "message": "整理完成 1 项"}

    def _fake_refresh(db, cfg, ctx):
        calls.append(("media_refresh", list(ctx.get("changed_dirs") or [])))
        if cfg.get("force_fail"):
            return {"ok": False, "message": "模拟刷库失败"}
        return {"ok": True, "message": "刷库完成"}

    def _fake_notify(db, cfg, ctx):
        calls.append(("notify", list(ctx.get("changed_dirs") or [])))
        return {"ok": True, "message": "已通知"}

    monkeypatch.setitem(modules.MODULE_HANDLERS, "monitor_organize", _fake_organize)
    monkeypatch.setitem(modules.MODULE_HANDLERS, "media_refresh", _fake_refresh)
    monkeypatch.setitem(modules.MODULE_HANDLERS, "notify", _fake_notify)

    client = _make_client(db_session)
    try:
        # 1) 测试 on_failure=stop（第 2 步失败时第 3 步不执行）
        w1 = client.post(
            "/api/workflows",
            json={
                "name": "遇错停止测试",
                "trigger_type": "manual",
                "on_failure": "stop",
                "steps": [
                    {"module": "monitor_organize", "enabled": True, "config": {}},
                    {"module": "media_refresh", "enabled": True, "config": {"force_fail": True}},
                    {"module": "notify", "enabled": True, "config": {}},
                ],
            },
        ).json()
        run1 = client.post(f"/api/workflows/{w1['id']}/run")
        assert run1.status_code == 200, run1.text
        body1 = run1.json()
        assert body1["status"] == "failed"
        assert len(body1["steps"]) == 2
        assert [c[0] for c in calls] == ["monitor_organize", "media_refresh"]
        assert calls[1][1] == ["/媒体库/电视剧/庆余年"]  # 上游 changed_dirs 成功传递给下游

        # 2) 测试 drama_hook（无新文件时跳过，有新文件时自动触发全链路）
        calls.clear()
        w2 = client.post(
            "/api/workflows",
            json={
                "name": "追剧后自动整理刷库",
                "trigger_type": "drama_hook",
                "hook_task_uids": ["uid-a"],
                "hook_require_new_files": True,
                "on_failure": "continue",
                "steps": [
                    {"module": "monitor_organize", "enabled": True, "config": {}},
                    {"module": "media_refresh", "enabled": True, "config": {}},
                    {"module": "notify", "enabled": True, "config": {}},
                ],
            },
        ).json()
        res_skip = engine.trigger_drama_hook_workflows(db_session, task_uids=["uid-a"], has_new_files=False)
        assert res_skip["triggered"] == []
        assert w2["id"] in res_skip["skipped"]

        res_go = engine.trigger_drama_hook_workflows(db_session, task_uids=["uid-a"], has_new_files=True)
        db_session.commit()
        assert res_go["triggered"] == [w2["id"]]
        assert [c[0] for c in calls] == ["monitor_organize", "media_refresh", "notify"]

        # 3) 测试 Webhook 脱敏、轮换密钥、鉴权与触发
        calls.clear()
        w3 = client.post(
            "/api/workflows",
            json={
                "name": "Webhook 触发流",
                "trigger_type": "webhook",
                "steps": [
                    {"module": "media_refresh", "enabled": True, "config": {}},
                    {"module": "notify", "enabled": True, "config": {}},
                ],
            },
        ).json()
        assert w3["webhook_token"] == "***"  # 列表/详情接口脱敏
        rot = client.post(f"/api/workflows/{w3['id']}/rotate-token")
        assert rot.status_code == 200
        plain_tok = rot.json()["webhook_token"]
        assert plain_tok and plain_tok != "***"

        # 错密钥 403
        bad_wh = client.post(f"/api/workflows/webhook/{w3['uid']}", headers={"X-Workflow-Token": "wrong"})
        assert bad_wh.status_code == 403

        # 正确密钥 + 透传路径
        ok_wh = client.post(
            f"/api/workflows/webhook/{w3['uid']}",
            headers={"X-Workflow-Token": plain_tok},
            json={"paths": ["/媒体库/电影/沙丘"]},
        )
        assert ok_wh.status_code == 200, ok_wh.text
        assert ok_wh.json()["status"] == "success"
        assert calls[0] == ("media_refresh", ["/媒体库/电影/沙丘"])

        # 查询运行列表与详情
        runs_resp = client.get(f"/api/workflows/{w3['id']}/runs")
        assert runs_resp.status_code == 200
        assert len(runs_resp.json()) == 1
        detail_resp = client.get(f"/api/workflows/runs/{runs_resp.json()[0]['id']}")
        assert detail_resp.status_code == 200
        assert len(detail_resp.json()["steps"]) == 2
    finally:
        fastapi_app.dependency_overrides.clear()
