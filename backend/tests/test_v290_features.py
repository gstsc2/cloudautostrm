"""v2.9.0 定向回归测试：配置一键克隆 + 三方差集对账 + 115 磁力离线下载完整闭环。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import uuid

from fastapi.testclient import TestClient
import pytest

from app.core.security import create_access_token
from app.db.session import SessionLocal
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.models.user import User
from app.models.workflow import Workflow
from app.services import dl302_strm, offline_downloads, three_way_reconcile


def _admin_headers() -> dict[str, str]:
    from app.core.deps import load_user_roles_permissions
    from app.core.security import hash_password
    from app.models.role import Role
    from app.services.setup import ensure_permissions_and_roles

    with SessionLocal() as db:
        ensure_permissions_and_roles(db)
        user = db.query(User).filter(User.username == "admin").first()
        if user is None:
            user = User(
                username="admin",
                email="admin@pytest.local",
                hashed_password=hash_password("AdminPass123!"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            admin_role = db.query(Role).filter(Role.name == "admin").first()
            if admin_role is not None:
                user.roles.append(admin_role)
            db.commit()
        _roles, perms = load_user_roles_permissions(db, user.id)
        token = create_access_token(subject=str(user.id), permissions=perms)
        return {"Authorization": f"Bearer {token}"}


def test_v290_clone_endpoints_task_organize_workflow() -> None:
    headers = _admin_headers()
    client = TestClient(app)

    with SessionLocal() as db:
        t = Task(
            task_uid=uuid.uuid4().hex,
            task_type="drama",
            taskname="测试克隆追剧",
            shareurl="https://pan.quark.cn/s/clonev290",
            savepath="/tv/clone",
            enabled=True,
        )
        src = MonitorSource(name="clone_src", account_name="acc", dir_path="/in", enabled=True)
        db.add_all([t, src])
        db.flush()
        ot = MonitorOrganizeTask(name="测试克隆整理", source_id=src.id, target_root="/out", enabled=True)
        wf = Workflow(
            uid=uuid.uuid4().hex,
            name="测试克隆工作流",
            enabled=True,
            trigger_type="webhook",
            webhook_token="orig-secret-token",
            steps_json='[{"module":"notify","enabled":true,"config":{}}]',
        )
        db.add_all([ot, wf])
        db.commit()
        t_id, ot_id, wf_id, src_id = t.id, ot.id, wf.id, src.id

    try:
        r_t = client.post(f"/api/tasks/{t_id}/clone", headers=headers)
        assert r_t.status_code == 200, r_t.text
        bt = r_t.json()
        assert bt["taskname"].endswith(" - 副本")
        assert bt["enabled"] is False
        assert bt["id"] != t_id

        r_o = client.post(f"/api/monitor-organize/tasks/{ot_id}/clone", headers=headers)
        assert r_o.status_code == 200, r_o.text
        bo = r_o.json()
        assert bo["name"].endswith(" - 副本")
        assert bo["enabled"] is False
        assert bo["id"] != ot_id

        r_w = client.post(f"/api/workflows/{wf_id}/clone", headers=headers)
        assert r_w.status_code == 200, r_w.text
        bw = r_w.json()
        assert bw["name"].endswith(" - 副本")
        assert bw["enabled"] is False
        assert bw["id"] != wf_id
        assert bw["uid"] != ""
    finally:
        with SessionLocal() as db:
            for tid in (t_id, bt["id"] if "bt" in locals() else None):
                if tid:
                    row = db.get(Task, tid)
                    if row:
                        db.delete(row)
            for oid in (ot_id, bo["id"] if "bo" in locals() else None):
                if oid:
                    row = db.get(MonitorOrganizeTask, oid)
                    if row:
                        db.delete(row)
            srow = db.get(MonitorSource, src_id)
            if srow:
                db.delete(srow)
            for wid in (wf_id, bw["id"] if "bw" in locals() else None):
                if wid:
                    row = db.get(Workflow, wid)
                    if row:
                        db.delete(row)
            db.commit()


def test_v290_three_way_reconcile_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_session) -> None:
    strm_root = tmp_path / "strm"
    (strm_root / "movies").mkdir(parents=True)
    (strm_root / "movies" / "synced.strm").write_text("http://127.0.0.1/d/synced.mkv\n", encoding="utf-8")
    (strm_root / "movies" / "orphan.strm").write_text("http://127.0.0.1/d/orphan.mkv\n", encoding="utf-8")

    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda db: {"strm_enabled": True, "strm_root_dir": str(strm_root), "strm_mode": "auto", "strm_prefix_url": "http://127.0.0.1"},
    )
    monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda db: [])
    monkeypatch.setattr(
        dl302_strm,
        "build_auto_strm_tree",
        lambda db, accs, pfx, cfg: (
            {
                "movies/synced.strm": "http://127.0.0.1/d/synced.mkv",
                "movies/missing.strm": "http://127.0.0.1/d/missing.mkv",
            },
            {},
        ),
    )

    tgt = ExternalMediaTarget(name="Emby本地", kind="emby", url="http://192.168.1.2:8096", token="tok", enabled=True)
    db_session.add(tgt)
    db_session.commit()

    res = three_way_reconcile.build_three_way_reconcile(db_session)
    assert res["summary"]["drive_cache_count"] == 2
    assert res["summary"]["strm_disk_count"] == 2
    assert res["summary"]["synced_count"] == 1
    assert res["summary"]["missing_strm_count"] == 1
    assert res["summary"]["orphan_strm_count"] == 1
    assert res["missing_strm"] == ["movies/missing.strm"]
    assert res["orphan_strm"] == ["movies/orphan.strm"]
    assert res["summary"]["pending_media_refresh_count"] == 2


def test_v290_offline_download_submit_poll_and_wake_organize(monkeypatch: pytest.MonkeyPatch, db_session) -> None:
    acc = DriveAccount(name="c115_main", drive_type="115", cookie="UID=12345_A1; CID=x; SEID=y", enabled=True, priority=10)
    src = MonitorSource(name="离线监控", source_type="offline", account_name="c115_main", dir_path="/离线下载", enabled=True)
    db_session.add_all([acc, src])
    db_session.flush()
    org = MonitorOrganizeTask(name="离线自动整理", source_id=src.id, target_root="/媒体库", enabled=True)
    task = Task(
        task_uid=uuid.uuid4().hex,
        task_type="offline",
        taskname="沙丘2 REMUX",
        shareurl="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        savepath="/离线下载",
        account_name="c115_main",
        enabled=True,
    )
    db_session.add_all([org, task])
    db_session.commit()

    class _Fake115:
        def submit_offline(self, urls, *, save_dir="/离线下载"):
            return {"task_id": "0123456789abcdef0123456789abcdef01234567", "wp_path_id": "999"}

        def query_offline(self, task_id):
            return {"state": "done", "percent": 100.0, "files": [{"name": "Dune2.mkv", "size": 1000}], "error": None}

    woken_ids: list[int] = []
    monkeypatch.setattr(offline_downloads, "_build_offline_adapter", lambda account: _Fake115())
    from app.services.monitor_organize import runner as org_runner

    monkeypatch.setattr(org_runner, "run_task", lambda db, task_obj, trigger="": woken_ids.append(int(task_obj.id)))

    sub = offline_downloads.submit_offline_task(db_session, task, trigger="test")
    assert sub["ok"] is True
    assert sub["offline_state"]["status"] == "downloading"

    polled = offline_downloads.poll_offline_tasks(db_session, trigger="test")
    assert polled["checked"] == 1
    assert polled["completed"] == 1
    assert polled["organize_woken"] == 1
    assert woken_ids == [org.id]
    st = offline_downloads.get_offline_state(task)
    assert st["status"] == "completed"
    assert st["linked_organize_triggered"] is True


def test_r2_56_library_repair_preview_returns_int_plan_id(fake_adapter, db_session) -> None:
    from app.services.library_repair import service as lr_service

    fake_adapter.add_file("/媒体库/电影/沙丘2/沙丘2.2024.2160p.mkv", size=2048)
    res = lr_service.preview_library_repair(
        db_session,
        root="/媒体库",
        scope="all",
        adapter_override=fake_adapter,
    )
    assert res["ok"] is True
    assert isinstance(res["plan_id"], int) and res["plan_id"] > 0


def test_r2_57_maintenance_cleanup_accepts_json_body_dry_run() -> None:
    headers = _admin_headers()
    client = TestClient(app)

    r = client.post(
        "/api/system/maintenance/cleanup",
        headers=headers,
        json={"dry_run": True, "operation_logs_retention_days": 90, "monitor_file_records_retention_days": 180},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True
    assert body["deleted_operation_logs"] == 0
    assert body["deleted_monitor_file_records"] == 0


def test_r2_58_cloud189_open_token_sms_flow_preserves_sson() -> None:
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter, Cloud189SecondValidRequired
    from app.extensions.adapters.drive_auth import DriveAuthRequired

    adapter = Cloud189Adapter(
        cookie="SSON=keep_my_sson_123",
        config={"SSON": "keep_my_sson_123", "username": "13800138000", "password": "secret"},
        no_login=True,
    )
    adapter._open_token_init_login_params = lambda sess: {"lt": "lt1", "reqId": "req1", "paramId": "p1", "pubKey": "k"}  # type: ignore[method-assign]

    def _fake_submit(sess, params, *, validate_code="", raise_second_valid=False):
        raise Cloud189SecondValidRequired(
            "需要短信校验",
            {
                **params,
                "mobile": "13800138000",
                "second_mode": "sms",
                "returnUrl": "https://m.cloud.189.cn/r",
            },
        )

    adapter._open_token_login_submit = _fake_submit  # type: ignore[method-assign]

    with pytest.raises(DriveAuthRequired) as exc_info:
        adapter.start_open_token_auth()
    assert exc_info.value.method == "sms"
    assert exc_info.value.payload.get("stage") == "open_token"

    # 提交短信后通过隔离 session 换取 refresh_token，不清空主 SSON
    adapter._second_valid_submit_sms = lambda lp, m, u, code, session=None: {"result": 0, "toUrl": "https://open/redirect"}  # type: ignore[method-assign]
    adapter._exchange_open_tokens_from_redirect = lambda sess, url: ("acc_tok_new", "ref_tok_new")  # type: ignore[method-assign]
    ok = adapter.submit_sms("654321")
    assert ok is True
    assert adapter.last_token_obtained is True
    assert adapter.last_token_pending is False
    assert adapter._cookie_kv.get("refresh_token") == "ref_tok_new"
    assert adapter._cookie_kv.get("SSON") == "keep_my_sson_123"


def test_f071_notification_retry_and_dedup(monkeypatch: pytest.MonkeyPatch, db_session) -> None:
    from app.services.notifications import legacy_notify, sender

    sender.clear_notify_dedup_cache()
    monkeypatch.setattr(sender, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0))

    calls: list[list[str] | None] = []

    def _fake_send(title, content, **kwargs):
        chs = kwargs.get("channels")
        calls.append(chs)
        if len(calls) == 1:
            return [{"channel": "bark", "ok": True}, {"channel": "tg", "ok": False, "error": "timeout"}]
        return [{"channel": "tg", "ok": True}]

    monkeypatch.setattr(legacy_notify, "send", _fake_send)
    res1 = sender.send_runtime(db_session, "入库通知", "沙丘2 已入库")
    assert len(calls) == 2
    assert calls[1] == ["tg"]  # 仅重试失败渠道，不重发 bark
    assert all(r["ok"] for r in res1)

    # 120s 内重复内容自动去重
    res2 = sender.send_runtime(db_session, "入库通知", "沙丘2 已入库")
    assert res2 == []
    assert len(calls) == 2
