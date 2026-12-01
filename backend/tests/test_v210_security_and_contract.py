"""v2.1.0 安全审计（H1-H5 / M1-M12）与契约审计（R1-R5 / BUG-012~025 / F-012 B-1）全量回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.deps import CurrentUser, get_current_user
from app.core.net_safety import sanitize_query_string, validate_outbound_url, validate_safe_regex
from app.core.permissions import (
    DRIVE_ACCOUNT_READ,
    DRIVE_ACCOUNT_WRITE,
    NOTIFY_READ,
    NOTIFY_WRITE,
    PLUGIN_READ,
    PLUGIN_WRITE,
    ROLE_READ,
    ROLE_WRITE,
    TASK_READ,
    TASK_RUN,
    TASK_WRITE,
    USER_READ,
    USER_WRITE,
)
from app.db.session import get_db
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.schemas.dl302_settings import DL302CASTaskItemOut
from app.services import dl302_strm
from app.services.monitor_organize import ai_provider, identify, local_adapter, naming, runner
from app.services.workflows import modules as wf_modules


def _make_client(
    db_session,
    *,
    user: User | None = None,
    roles: list[str] | None = None,
    permissions: set[str] | None = None,
) -> TestClient:
    if user is None:
        user = User(id=1, username="admin", email="admin@local.test", hashed_password="x", is_active=True)

    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=user,
            roles=roles if roles is not None else ["admin"],
            permissions=permissions
            if permissions is not None
            else {
                TASK_READ,
                TASK_WRITE,
                TASK_RUN,
                DRIVE_ACCOUNT_READ,
                DRIVE_ACCOUNT_WRITE,
                USER_READ,
                USER_WRITE,
                ROLE_READ,
                ROLE_WRITE,
                NOTIFY_READ,
                NOTIFY_WRITE,
                PLUGIN_READ,
                PLUGIN_WRITE,
            },
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


def test_h1_drive_accounts_mask_secrets_and_preserve_on_update(db_session):
    """H1 / BUG-013：GET /api/drive-accounts 必须脱敏 cookie/token，PATCH 提交脱敏值自动保留原凭据。"""
    client = _make_client(db_session)
    try:
        create_res = client.post(
            "/api/drive-accounts",
            json={
                "name": "quark-secret-test",
                "drive_type": "quark",
                "config": {"cookie": "__puus=SUPER_SECRET_COOKIE_VALUE_9876", "lsdir_cache_path": "/Media"},
            },
        )
        assert create_res.status_code == 200, create_res.text
        created = create_res.json()
        assert "SUPER_SECRET_COOKIE_VALUE_9876" not in json.dumps(created)
        assert "****" in created["config"]["cookie"]
        assert created["config"]["lsdir_cache_path"] == "/Media"

        list_res = client.get("/api/drive-accounts")
        assert list_res.status_code == 200
        assert "SUPER_SECRET_COOKIE_VALUE_9876" not in list_res.text

        # 前端编辑抽屉把脱敏后的 config 改完其它字段原样回传，原 cookie 必须保留不丢失
        patch_res = client.patch(
            f"/api/drive-accounts/{created['id']}",
            json={
                "config": {
                    "cookie": created["config"]["cookie"],
                    "lsdir_cache_path": "/Media/Updated",
                }
            },
        )
        assert patch_res.status_code == 200, patch_res.text
        row = db_session.get(DriveAccount, created["id"])
        assert row is not None
        assert "SUPER_SECRET_COOKIE_VALUE_9876" in (row.cookie or "")
        assert "/Media/Updated" in (row.config_json or "")
    finally:
        app.dependency_overrides.clear()


def test_h2_rbac_privilege_escalation_delete_user_and_extra_forbid(db_session):
    """H2 / BUG-016 + BUG-021 + BUG-022：阻断提权链、保护 admin 角色与最后管理员、支持 DELETE /users/{id}、拒绝未知字段。"""
    p_user_write = Permission(code=USER_WRITE, name="写用户")
    p_role_write = Permission(code=ROLE_WRITE, name="写角色")
    p_drive_read = Permission(code=DRIVE_ACCOUNT_READ, name="读网盘")
    db_session.add_all([p_user_write, p_role_write, p_drive_read])
    db_session.flush()

    admin_role = Role(name="admin", description="内置管理员")
    admin_role.permissions = [p_user_write, p_role_write, p_drive_read]
    op_role = Role(name="operator", description="运维")
    op_role.permissions = [p_user_write, p_role_write]
    db_session.add_all([admin_role, op_role])
    db_session.flush()

    admin_user = User(username="rootadmin", email="root@local.test", hashed_password="x", is_active=True)
    admin_user.roles = [admin_role]
    op_user = User(username="opuser", email="op@local.test", hashed_password="x", is_active=True)
    op_user.roles = [op_role]
    target_user = User(username="probe_viewer", email="probe@local.test", hashed_password="x", is_active=False)
    db_session.add_all([admin_user, op_user, target_user])
    db_session.commit()

    # 1. 非 admin（仅有 user:write + role:write）企图给自己加 admin 角色或给角色加 drive_account:read -> 403
    op_client = _make_client(
        db_session,
        user=op_user,
        roles=["operator"],
        permissions={USER_READ, USER_WRITE, ROLE_READ, ROLE_WRITE},
    )
    try:
        esc1 = op_client.post(f"/api/users/{op_user.id}/roles", json={"role_ids": [admin_role.id]})
        assert esc1.status_code == 403

        esc2 = op_client.post(f"/api/roles/{op_role.id}/permissions", json={"permission_ids": [p_drive_read.id]})
        assert esc2.status_code == 403

        # 禁止修改/删除内置 admin 角色
        assert op_client.patch(f"/api/roles/{admin_role.id}", json={"description": "hacked"}).status_code == 403
        assert op_client.delete(f"/api/roles/{admin_role.id}").status_code == 403

        # 仅持 user:write（无 role:write）连分配角色接口都进不去
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user=op_user, roles=["operator"], permissions={USER_READ, USER_WRITE}
        )
        assert op_client.post(f"/api/users/{op_user.id}/roles", json={"role_ids": [op_role.id]}).status_code == 403
    finally:
        app.dependency_overrides.clear()

    # 2. admin 侧：BUG-021 未知字段拒绝（422 且不回显密码值），BUG-022 DELETE /users/{id} + 防自删/防删最后 admin
    admin_client = _make_client(db_session, user=admin_user, roles=["admin"])
    try:
        bad_user = admin_client.post(
            "/api/users",
            json={"username": "newu", "email": "newu@local", "password": "MySecretPassword!1", "role_ids": [1]},
        )
        assert bad_user.status_code == 422
        assert "MySecretPassword!1" not in bad_user.text

        bad_role = admin_client.post("/api/roles", json={"name": "custom1", "permission_codes": ["task:read"]})
        assert bad_role.status_code == 422

        # 禁止自删与停用最后一个 admin
        assert admin_client.delete(f"/api/users/{admin_user.id}").status_code == 400
        assert admin_client.patch(f"/api/users/{admin_user.id}/status", json={"is_active": False}).status_code == 400

        # 正常删除冗余账号
        del_res = admin_client.delete(f"/api/users/{target_user.id}")
        assert del_res.status_code == 200
        assert del_res.json()["ok"] is True
        assert db_session.get(User, target_user.id) is None
    finally:
        app.dependency_overrides.clear()


def test_h3_ai_ssrf_and_key_exfiltration_blocked(db_session, monkeypatch):
    """H3 / BUG-015：禁止 GET /ai-models?base_url 劫持已存密钥；禁止回环/元数据/高危端口；更换 host 不外送已存密钥。"""
    client = _make_client(db_session)
    try:
        # 先保存一个合法局域网网关（如 192.168.9.117:17863 必须允许，不破坏 NAS 场景）
        save_res = client.put(
            "/api/monitor-organize/ai-config",
            json={
                "enabled": True,
                "base_url": "http://192.168.9.117:17863/v1",
                "model": "cn:glm-5.3-flash",
                "api_key": "sk-real-secret-key-9999",
            },
        )
        assert save_res.status_code == 200, save_res.text

        # 元数据 / 回环 / Docker 2375 端口均被拦截
        for bad_url in (
            "http://169.254.169.254/latest/meta-data",
            "http://127.0.0.1:5115/v1",
            "http://localhost:8000/v1",
            "http://192.168.9.117:2375/v1",
        ):
            r = client.put("/api/monitor-organize/ai-config", json={"base_url": bad_url})
            assert r.status_code == 400, f"expected 400 for {bad_url}, got {r.status_code}"

        # GET /ai-models?base_url=外部攻击者地址 -> 400（绝不发请求、绝不外送已保存密钥）
        called = {"n": 0}

        def _should_not_call(*args, **kwargs):
            called["n"] += 1
            raise AssertionError("SSRF request must not be issued")

        monkeypatch.setattr("app.services.monitor_organize.ai_provider.requests.get", _should_not_call)
        monkeypatch.setattr("app.services.monitor_organize.ai_provider.requests.post", _should_not_call)

        evil_models = client.get("/api/monitor-organize/ai-models?base_url=http://192.168.9.117:5299")
        assert evil_models.status_code == 400
        assert called["n"] == 0

        # POST /ai-config/test 更换 host 且不提供新 api_key -> 拒绝外送已存密钥
        evil_test = client.post(
            "/api/monitor-organize/ai-config/test",
            json={"base_url": "http://192.168.9.117:5299/v1", "model": "gpt-4o-mini"},
        )
        assert evil_test.status_code == 200
        assert evil_test.json()["ok"] is False
        assert "API Key" in (evil_test.json()["error"] or "")
        assert called["n"] == 0
    finally:
        app.dependency_overrides.clear()


def test_h4_local_source_path_whitelist_and_apply_permission(db_session, tmp_path, monkeypatch):
    """H4 / BUG-017：禁止 /etc 与应用数据目录作为本地整理源；apply 需要 TASK_WRITE；LocalAdapter 阻断越界路径。"""
    client = _make_client(db_session)
    try:
        # 1. /etc 与 /app/backend/data 必须被拒
        r_etc = client.post(
            "/api/monitor-organize/sources",
            json={"source_type": "local", "name": "evil-etc", "dir_path": "/etc"},
        )
        assert r_etc.status_code == 422

        r_data = client.post(
            "/api/monitor-organize/sources",
            json={"source_type": "local", "name": "evil-data", "dir_path": "/app/backend/data"},
        )
        assert r_data.status_code == 422

        # 2. LocalAdapter 直接调用也拦截 /etc
        la = local_adapter.LocalAdapter()
        assert la.ls_dir("/etc")["code"] == -1
        assert la.delete(["/etc/hosts"])["code"] == -1

        # 3. 仅有 TASK_RUN（无 TASK_WRITE）不能调用 /apply
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user=User(id=9, username="runner", email="r@local", hashed_password="x", is_active=True),
            roles=["runner"],
            permissions={TASK_READ, TASK_RUN},
        )
        apply_res = client.post("/api/monitor-organize/tasks/1/apply")
        assert apply_res.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_h5_notifications_and_plugins_mask_secrets_and_encrypt(db_session):
    """H5 / BUG-025：通知与插件配置出参脱敏，PATCH 提交脱敏占位符保留原值，且插件配置加密落库。"""
    client = _make_client(db_session)
    try:
        patch_n = client.patch(
            "/api/notifications/config",
            json={"config": {"TG_BOT_TOKEN": "123456789:ABCDEF_SECRET_TG_TOKEN", "TG_USER_ID": "998877"}},
        )
        assert patch_n.status_code == 200
        body = patch_n.json()
        assert "ABCDEF_SECRET_TG_TOKEN" not in json.dumps(body)
        assert "****" in body["config"]["TG_BOT_TOKEN"]
        assert body["config"]["TG_USER_ID"] == "998877"

        # 再次 PATCH 只改 TG_USER_ID 并带回脱敏的 TG_BOT_TOKEN，原 token 保留
        patch_n2 = client.patch(
            "/api/notifications/config",
            json={"config": {"TG_BOT_TOKEN": body["config"]["TG_BOT_TOKEN"], "TG_USER_ID": "112233"}},
        )
        assert patch_n2.status_code == 200
        from app.services.notifications.settings import get_runtime_notification_config

        runtime_cfg = get_runtime_notification_config(db_session)
        assert runtime_cfg["TG_BOT_TOKEN"] == "123456789:ABCDEF_SECRET_TG_TOKEN"
        assert runtime_cfg["TG_USER_ID"] == "112233"

        # 验证 notification_settings 落库密文
        raw_db_val = db_session.execute(text("SELECT config_json FROM notification_settings WHERE id = 1")).scalar_one()
        assert str(raw_db_val).startswith("enc:v1:")
        assert "ABCDEF_SECRET_TG_TOKEN" not in str(raw_db_val)
    finally:
        app.dependency_overrides.clear()


def test_bug012_plan_on_apply_task_stays_dry_run(db_session, tmp_path):
    """BUG-012：task.mode=apply 时执行 plan（复用的 run.mode='dry_run'）绝不能真落盘，且能解锁后续 apply。"""
    in_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    src_file = in_dir / "沙丘2.Dune.Part.Two.2024.2160p.mkv"
    src_file.write_bytes(b"movie-data")

    src = MonitorSource(source_type="local", name="s", account_name="", dir_path=str(in_dir))
    db_session.add(src)
    db_session.flush()
    task = MonitorOrganizeTask(
        name="t-apply-mode",
        source_id=src.id,
        target_root=str(out_dir),
        mode="apply",
        use_tmdb=False,
        ai_enabled=False,
    )
    db_session.add(task)
    db_session.flush()

    # 模拟 _execute_task(mode="dry_run") 创建的 run，再由后台线程调用 run_task(db, task, mode=run.mode, run=run)
    run = runner.create_run(db_session, task, mode="dry_run", trigger="manual")
    runner.run_task(db_session, task, run=run, lock_held=False)
    assert run.mode == "dry_run"
    assert run.status == "success"
    assert src_file.exists(), "plan 阶段绝不能移动源文件"
    assert not any(out_dir.rglob("*.mkv")), "plan 阶段绝不能向目标目录写入文件"


def test_bug014_tmdb_fuzzy_false_positive_prevented():
    """BUG-014：影片A.2020.mkv 不应被短词包含规则误命中为 影片 (2021)。"""
    score_wrong = identify._score_candidate(
        {"title": "影片", "original_title": "Film", "release_date": "2021-05-01", "media_type": "movie"},
        title="影片A",
        alt_title="",
        year=2020,
        media_type="movie",
    )
    assert score_wrong < 0.55, f"误命中分数过高：{score_wrong}"

    score_exact = identify._score_candidate(
        {"title": "沙丘2", "original_title": "Dune: Part Two", "release_date": "2024-03-01", "media_type": "movie"},
        title="沙丘2",
        alt_title="Dune Part Two",
        year=2024,
        media_type="movie",
    )
    assert score_exact >= 1.0


def test_bug018_run_all_and_openapi_and_contract_fixes(db_session, tmp_path):
    """BUG-018 / BUG-019 / BUG-020 / BUG-023 / M6 / M10 / F-012 B-1 综合契约回归。"""
    # BUG-019 ReDoS 防护
    for evil in ("(a+)+$", "(a*)*b", "([a-zA-Z]+)*", "x" * 600):
        try:
            validate_safe_regex(evil)
            raise AssertionError(f"should reject unsafe regex: {evil[:30]}")
        except ValueError:
            pass
    assert naming.apply_identify_rules("a" * 100 + "!", [{"rule_type": "regex_replace", "pattern": "(a+)+$", "replacement": "x"}]) == "a" * 100 + "!"

    # BUG-020 无通知渠道时不返回假成功
    notify_out = wf_modules._run_notify(db_session, {}, {"workflow_name": "测试流", "trigger_source": "manual"})
    assert notify_out.get("skipped") is True
    assert "未配置" in notify_out.get("message", "")

    # BUG-023 DL302CASTaskItemOut 保留 error_class
    cas_item = DL302CASTaskItemOut(id=1, status="failed", error_class="auth_expired", last_error="token invalid")
    assert cas_item.error_class == "auth_expired"

    # M6 STRM 路径穿越防护
    strm_root = tmp_path / "strm_out"
    res = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="auto",
        tree={"../../escaped.strm": "http://127.0.0.1/dl/x", "movies/ok.strm": "http://127.0.0.1/dl/ok"},
    )
    assert not (tmp_path / "escaped.strm").exists()
    assert (strm_root / "movies" / "ok.strm").exists()
    assert res["generated_files"] >= 1

    # M7 query 敏感参数打码
    assert sanitize_query_string("token=secret123&page=1") == "token=%2A%2A%2A&page=1"

    client = _make_client(db_session)
    try:
        # BUG-018 /tasks/run-all 与 /tasks/run-all/stream 不再 404
        run_all = client.post("/api/tasks/run-all")
        assert run_all.status_code == 200
        assert run_all.json()["ok"] is True

        # M10 proxy-image 拒绝 evildouban.com
        bad_img = client.get("/api/media/proxy-image?url=https://evildouban.com/a.jpg")
        assert bad_img.status_code == 400

        # F-012 B-1 /api/openapi.json 需鉴权后可用
        oas = client.get("/api/openapi.json")
        assert oas.status_code == 200
        assert "/api/tasks/run-all" in oas.json().get("paths", {})
    finally:
        app.dependency_overrides.clear()


def test_bug_027_028_029_docs_auth_chinese_dirs_and_tv_capacity():
    """回归：BUG-027 文档默认关闭与 OpenAPI 鉴权、BUG-028 中文容器目录跳过、BUG-029 夸克/UC TV 扫码容量提示。"""
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.extensions.adapters.uc_adapter import UCAdapter

    # BUG-027: 未登录时 /api/docs 与 /api/redoc 返回 404，/api/openapi.json 返回 401
    app.dependency_overrides.clear()
    anon_client = TestClient(app)
    assert anon_client.get("/api/docs").status_code == 404
    assert anon_client.get("/api/redoc").status_code == 404
    assert anon_client.get("/api/openapi.json").status_code == 401

    # BUG-028: 中文容器目录（/下载、/临时、/待整理）不能被当成作品名
    for container in ("/下载", "/临时", "/待整理", "/未分类", "/新文件"):
        assert identify.work_title_from_parent(container) == ""
        parsed = identify.parse_media_name("影片A.2020.1080p.mkv", parent_dir=container)
        assert parsed.title == "影片A", f"container={container} got title={parsed.title}"
        assert parsed.year == 2020

    # BUG-029: 夸克 / UC 仅 TV 凭据（无 cookie）时不静默返回全 null，明确标注 capacity_supported=False 与原因
    for adapter_cls in (QuarkAdapter, UCAdapter):
        ad = adapter_cls(
            cookie="",
            config={"cookie": "", "refresh_token": "rt_demo", "device_id": "dev_demo", "query_token": "qt_demo"},
        )
        profile = ad.get_account_config()
        assert profile["capacity_supported"] is False
        assert "Cookie" in (profile["capacity_reason"] or "")
        assert profile["raw"]["tv_only"] is True
        assert profile["used_space"] is None
        assert profile["total_space"] is None


def test_bug_030_031_032_033_f013_f014_full_coverage(db_session, tmp_path, monkeypatch):
    """回归：BUG-030 缺 Cookie 明确报错、BUG-031 通知测试无渠道 ok=False、BUG-032 STRM 未启用 ok=False、BUG-033+F-013 整理后刷 lsdir+cache_stale、F-014 strm_layout flat/account 切换与同名冲突保护。"""
    import json
    from types import SimpleNamespace

    from app.models.dl302_setting import DL302Setting
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.models.monitor_source import MonitorSource
    from app.services import dl302_strm
    from app.services.media_post import strm as media_post_strm

    client = _make_client(db_session)
    try:
        # 1. BUG-030: 夸克 TV 扫码账号（cookie 为空）browse 与 monitor source 扫描报 DRIVE_ACCOUNT_COOKIE_MISSING
        tv_acc = DriveAccount(
            name="quark-tv-only",
            drive_type="quark",
            cookie="",
            config_json=json.dumps({"cookie": "", "refresh_token": "rt_only", "device_id": "d1", "query_token": "q1"}),
            enabled=True,
            runtime_status="active",
        )
        db_session.add(tv_acc)
        db_session.flush()

        browse_res = client.post("/api/tasks/drive/browse", json={"account_name": "quark-tv-only", "dir_path": "/"})
        assert browse_res.status_code == 400
        assert browse_res.json().get("code") == "DRIVE_ACCOUNT_COOKIE_MISSING"

        src = MonitorSource(name="quark-src", source_type="account", account_name="quark-tv-only", dir_path="/转存目录")
        db_session.add(src)
        db_session.flush()
        scan_res = client.post(f"/api/monitor-organize/sources/{src.id}/scan")
        assert scan_res.status_code == 400
        assert scan_res.json().get("code") in ("DRIVE_ACCOUNT_COOKIE_MISSING", "MONITOR_ADAPTER_ERROR")

        # 2. BUG-031: POST /notifications/test 无启用渠道时返回 ok=False + 明确提示
        notify_res = client.post("/api/notifications/test", json={"title": "t", "content": "c"})
        assert notify_res.status_code == 200
        nb = notify_res.json()
        assert nb["ok"] is False
        assert nb["results"] == []
        assert "没有启用" in nb["message"]

        # 3. BUG-032: POST /dl302/strm/generate 在 strm_enabled=False 时返回 ok=False
        gen_disabled = client.post("/api/dl302/strm/generate", json={"mode": "independent"})
        assert gen_disabled.status_code == 200
        assert gen_disabled.json()["ok"] is False
        assert "未启用" in gen_disabled.json()["message"]

        # 4. F-014: strm_layout = flat / account 切换与多账号同名冲突保护
        strm_root = tmp_path / "strm_f014"
        acc1 = DriveAccount(
            name="夸克主账号",
            drive_type="quark",
            cookie="__puus=abc",
            config_json=json.dumps({"cookie": "__puus=abc", "lsdir_cache_path": "/媒体库", "strm_scan_path": "/媒体库"}),
            enabled=True,
            runtime_status="active",
        )
        acc2 = DriveAccount(
            name="夸克备账号",
            drive_type="quark",
            cookie="__puus=def",
            config_json=json.dumps({"cookie": "__puus=def", "lsdir_cache_path": "/媒体库", "strm_scan_path": "/媒体库"}),
            enabled=True,
            runtime_status="active",
        )
        db_session.add_all([acc1, acc2])
        db_session.flush()

        db_session.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=acc1.id,
                    drive_type="quark",
                    fid="f1",
                    parent_fid="0",
                    name="沙丘2.2024.mkv",
                    full_path="/媒体库/电影/外语电影/沙丘2 (2024)/沙丘2.2024.mkv",
                    is_dir=False,
                    size=1024,
                ),
                DriveAccountLsdirCache(
                    account_id=acc2.id,
                    drive_type="quark",
                    fid="f2",
                    parent_fid="0",
                    name="沙丘2.2024.mkv",
                    full_path="/媒体库/电影/外语电影/沙丘2 (2024)/沙丘2.2024.mkv",
                    is_dir=False,
                    size=2048,
                ),
            ]
        )
        db_session.flush()

        # PATCH 开启 STRM + independent + flat（无需手动点生成，自动重建）
        monkeypatch.setattr("app.api.routes.dl302_settings.reload_dl302", lambda: (True, "ok"))
        patch_flat = client.patch(
            "/api/dl302/config",
            json={
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "flat",
                "strm_root_dir": str(strm_root).replace("\\", "/") if str(strm_root).startswith("/") else "/" + str(strm_root).replace("\\", "/"),
                "strm_prefix_url": "http://192.168.9.117:5226",
            },
        )
        # 在 Windows 上 tmp_path 形如 C:/...，validate_strm_root_dir 要求 / 开头；因此直接测 rebuild_dl302_strm 落盘 + API 配置读写
        patch_cfg = client.patch(
            "/api/dl302/config",
            json={
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "flat",
                "strm_prefix_url": "http://192.168.9.117:5226",
            },
        )
        assert patch_cfg.status_code == 200
        assert patch_cfg.json()["strm_layout"] == "flat"

        # 真落盘校验 flat + 同名冲突自动退回账号子目录 + 切回 account 自动清理旧文件
        row = db_session.query(DL302Setting).first()
        assert row is not None
        monkeypatch.setattr(
            dl302_strm,
            "load_effective_strm_config",
            lambda _db, mode=None: {
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "flat",
                "strm_root_dir": str(strm_root),
                "strm_prefix_url": "http://192.168.9.117:5226",
                "strm_include_cas_root_dir": False,
                "strm_source_priority": "video_first",
                "cas_root_dir": None,
            },
        )
        r_flat = dl302_strm.rebuild_dl302_strm(db_session, trigger="test_flat", persist_prefix_if_empty=False)
        assert r_flat["ok"] is True
        assert r_flat["collisions"] == 1
        flat_file = strm_root / "电影" / "外语电影" / "沙丘2 (2024)" / "沙丘2.2024.strm"
        collision_file = strm_root / "夸克备账号" / "电影" / "外语电影" / "沙丘2 (2024)" / "沙丘2.2024.strm"
        assert flat_file.exists()
        # v2.30.0: flat 布局同名文件按优先级去重，不再在根目录生成 <账号名>/ 幽灵目录
        assert not collision_file.exists()

        # 切回 account 布局：旧 flat 路径自动删除，account 路径生成
        monkeypatch.setattr(
            dl302_strm,
            "load_effective_strm_config",
            lambda _db, mode=None: {
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "account",
                "strm_root_dir": str(strm_root),
                "strm_prefix_url": "http://192.168.9.117:5226",
                "strm_include_cas_root_dir": False,
                "strm_source_priority": "video_first",
                "cas_root_dir": None,
            },
        )
        r_acc = dl302_strm.rebuild_dl302_strm(db_session, trigger="test_account", persist_prefix_if_empty=False)
        assert r_acc["ok"] is True
        assert not flat_file.exists()
        assert (strm_root / "夸克主账号" / "电影" / "外语电影" / "沙丘2 (2024)" / "沙丘2.2024.strm").exists()
        assert collision_file.exists()

        # 5. BUG-033 + F-013: 整理后处理 strm 自动前置刷新定向 lsdir 缓存；失败时标注 cache_stale
        refreshed_calls: list[dict] = []

        def _fake_refresh(account_id, **kwargs):
            refreshed_calls.append({"account_id": account_id, **kwargs})
            return SimpleNamespace(scanned_dirs=2, cached_items=5)

        monkeypatch.setattr("app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths", _fake_refresh)
        monkeypatch.setattr(
            media_post_strm,
            "maybe_auto_generate_dl302_strm",
            lambda _db, source="": {
                "ok": True,
                "mode": "independent",
                "generated_files": 2,
                "added_files": 1,
                "updated_files": 0,
                "message": "ok",
            },
        )
        cloud_src = MonitorSource(name="quark-real", source_type="account", account_name="夸克主账号", dir_path="/转存目录")
        db_session.add(cloud_src)
        db_session.flush()
        fake_task = SimpleNamespace(source_id=cloud_src.id, action="move", target_root="/媒体库")
        fake_items = [SimpleNamespace(status="applied", target_dir="电影/外语电影/沙丘2 (2024)")]
        logs: list[str] = []
        post_ok = media_post_strm.generate_strm(db_session, logs, task=fake_task, items=fake_items)
        assert post_ok["ok"] is True
        assert post_ok["cache_refreshed"] == 5
        assert len(refreshed_calls) == 1
        assert refreshed_calls[0]["savepath"] == "/媒体库"
        assert "电影/外语电影/沙丘2 (2024)" in (refreshed_calls[0]["relative_dir_paths"] or [])

        # 模拟缓存刷新异常 -> F-013 返回 reason="cache_stale"
        monkeypatch.setattr(
            "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        post_stale = media_post_strm.generate_strm(db_session, logs, task=fake_task, items=fake_items)
        assert post_stale["ok"] is True
        assert post_stale.get("reason") == "cache_stale"
    finally:
        app.dependency_overrides.clear()


def test_f036_bug034_bug036_quark_web_qr_probe_error_and_302_guard(db_session, monkeypatch, tmp_path):
    """覆盖 F-036（夸克网页扫码自动获取 Cookie）、BUG-034（探测失败透传具体原因）、BUG-036（TV 账号不参与 302/STRM/CAS）。"""
    import requests
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.models.dl302_setting import DL302Setting
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import dl302_strm, drive_accounts as drive_accounts_svc

    client = _make_client(db_session)
    try:
        # 1. F-036: 夸克预扫码走标准网页扫码分支，确认后自动组装并下发网页 Cookie（__puus / __pus）
        fake_token_resp = MagicMock()
        fake_token_resp.raise_for_status.return_value = None
        fake_token_resp.json.return_value = {
            "status": 2000000,
            "message": "ok",
            "data": {"members": {"token": "tok_web_quark_123"}},
        }
        fake_poll_wait = MagicMock()
        fake_poll_wait.raise_for_status.return_value = None
        fake_poll_wait.json.return_value = {"status": 50004001, "message": "Query result is empty"}

        fake_poll_ok = MagicMock()
        fake_poll_ok.raise_for_status.return_value = None
        fake_poll_ok.json.return_value = {
            "status": 2000000,
            "message": "ok",
            "data": {"members": {"service_ticket": "st_quark_ticket_999"}},
        }

        fake_sess = requests.Session()
        fake_sess.cookies.set("__pus", "pus_val_1", domain=".quark.cn")
        fake_sess.cookies.set("__puus", "puus_val_2", domain="drive-pc.quark.cn")
        fake_sess.cookies.set("b-user-id", "uid_3", domain=".quark.cn")

        with patch("requests.Session.get", return_value=fake_token_resp):
            r_start = client.post("/api/drive-accounts/auth/qrcode/start", json={"drive_type": "quark"})
        assert r_start.status_code == 200, r_start.text
        b_start = r_start.json()
        assert b_start["payload"]["qrcode_image"].startswith("data:image/svg+xml;base64,")
        sid = b_start["session_id"]

        with patch("requests.get", return_value=fake_poll_wait):
            r_wait = client.post(f"/api/drive-accounts/auth/qrcode/{sid}/poll")
        assert r_wait.status_code == 200
        assert r_wait.json()["confirmed"] is False
        assert r_wait.json()["status"] == "WAITING"

        def _fake_exchange(service_ticket, initial_cookies=None):
            assert service_ticket == "st_quark_ticket_999"
            return QuarkAdapter._assemble_web_cookie_string(fake_sess.cookies)

        with (
            patch("requests.get", return_value=fake_poll_ok),
            patch.object(QuarkAdapter, "_exchange_web_service_ticket", side_effect=_fake_exchange),
        ):
            r_ok = client.post(f"/api/drive-accounts/auth/qrcode/{sid}/poll")
        assert r_ok.status_code == 200, r_ok.text
        b_ok = r_ok.json()
        assert b_ok["confirmed"] is True
        cookie_out = b_ok["config_patch"]["cookie"]
        assert "__puus=puus_val_2" in cookie_out
        assert "__pus=pus_val_1" in cookie_out

        # 2. BUG-034: 探测失败透传具体原因，而非笼统「驱动初始化失败」
        bad_cookie_acc = DriveAccount(
            name="夸克坏Cookie",
            drive_type="quark",
            cookie="__puus=expired_token",
            config_json=json.dumps({"cookie": "__puus=expired_token", "lsdir_cache_path": "/媒体库"}, ensure_ascii=False),
            enabled=True,
        )
        db_session.add(bad_cookie_acc)
        db_session.commit()

        fake_401 = MagicMock()
        fake_401.status_code = 401
        fake_401.json.return_value = {"status": 401, "code": 31001, "message": "require login"}
        with patch.object(QuarkAdapter, "_send_request", return_value=fake_401):
            snap = drive_accounts_svc._load_drive_account_snapshot(db_session, bad_cookie_acc.id)
            outcome = drive_accounts_svc._probe_drive_account_snapshot(snap)
            drive_accounts_svc._apply_probe_outcome(bad_cookie_acc, outcome)
            db_session.commit()
        assert bad_cookie_acc.runtime_status == "inactive"
        assert bad_cookie_acc.last_error is not None
        assert bad_cookie_acc.last_error != "驱动初始化失败"
        assert "失效" in bad_cookie_acc.last_error or "Cookie" in bad_cookie_acc.last_error

        # 3. BUG-036: 仅有 TV 扫码凭据（无 Cookie）的夸克账号必须与网页 Cookie 账号严格区分
        tv_acc = DriveAccount(
            name="夸克TV账号",
            drive_type="quark",
            cookie="",
            config_json=json.dumps(
                {
                    "cookie": "",
                    "refresh_token": "tv_rt_xyz",
                    "device_id": "tv_dev_1",
                    "lsdir_cache_path": "/媒体库",
                    "strm_scan_path": "/媒体库",
                },
                ensure_ascii=False,
            ),
            enabled=True,
            runtime_status="active",
        )
        db_session.add(tv_acc)
        db_session.commit()
        db_session.add(
            DriveAccountLsdirCache(
                account_id=tv_acc.id,
                drive_type="quark",
                parent_fid="0",
                fid="f_tv_1",
                full_path="/媒体库/电影/测试片.mkv",
                name="测试片.mkv",
                is_dir=False,
                size=1024,
            )
        )
        db_session.add(
            DL302Setting(
                config_kv="StrmEnabled=true;StrmMode=independent;StrmLayout=flat;StrmRootDir=/strm;StrmPrefixURL=http://192.168.9.117:5226;CASRootDir=/cas"
            )
        )
        db_session.commit()

        # GET /api/dl302/drivers 暴露 credential_mode="tv_only" 与 supports_302=False
        drivers_res = client.get("/api/dl302/drivers")
        assert drivers_res.status_code == 200
        quark_driver = next(d for d in drivers_res.json() if d["code"] == "quark")
        tv_driver_acc = next(a for a in quark_driver["accounts"] if a["account_id"] == tv_acc.id)
        assert tv_driver_acc["credential_mode"] == "tv_only"
        assert tv_driver_acc["supports_302"] is False
        assert tv_driver_acc["supports_cas"] is False

        # GET /api/dl302/config 的 strm_summary 暴露 cookie_missing_accounts
        cfg_res = client.get("/api/dl302/config")
        assert cfg_res.status_code == 200
        summary = cfg_res.json()["strm_summary"]
        assert summary["source_account_count"] == 0
        assert summary["unsupported_account_count"] == 1
        assert summary["cookie_missing_accounts"][0]["account_id"] == tv_acc.id

        # rebuild_dl302_strm 不再为 TV 账号生成无法播放的 .strm，返回 skipped_accounts=1 + reason="tv_only_no_cookie"
        strm_root = tmp_path / "strm_bug036"
        monkeypatch.setattr(
            dl302_strm,
            "load_effective_strm_config",
            lambda _db, mode=None: {
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "flat",
                "strm_root_dir": str(strm_root),
                "strm_prefix_url": "http://192.168.9.117:5226",
                "strm_include_cas_root_dir": False,
                "strm_source_priority": "video_first",
                "cas_root_dir": None,
            },
        )
        r_tv_strm = dl302_strm.rebuild_dl302_strm(db_session, trigger="test_tv_only", persist_prefix_if_empty=False)
        assert r_tv_strm["ok"] is True
        assert r_tv_strm["generated_files"] == 0
        assert r_tv_strm["skipped_accounts"] == 1
        assert r_tv_strm["reason"] == "tv_only_no_cookie"
        assert len(r_tv_strm["cookie_missing_accounts"]) == 1

        # POST /api/dl302/cas/accounts/{tv_acc.id}/tasks 被拦截为 400 DRIVE_ACCOUNT_COOKIE_MISSING
        cas_res = client.post(f"/api/dl302/cas/accounts/{tv_acc.id}/tasks", json={"fast_compute": False})
        assert cas_res.status_code == 400
        assert cas_res.json()["code"] == "DRIVE_ACCOUNT_COOKIE_MISSING"

        # 补上网页 Cookie 后立刻恢复为 cookie 模式并正常生成 .strm
        tv_acc.cookie = "__puus=real_web_cookie"
        tv_acc.config_json = json.dumps(
            {
                "cookie": "__puus=real_web_cookie",
                "refresh_token": "tv_rt_xyz",
                "lsdir_cache_path": "/媒体库",
                "strm_scan_path": "/媒体库",
            },
            ensure_ascii=False,
        )
        db_session.commit()

        drivers_res2 = client.get("/api/dl302/drivers")
        quark_driver2 = next(d for d in drivers_res2.json() if d["code"] == "quark")
        web_driver_acc = next(a for a in quark_driver2["accounts"] if a["account_id"] == tv_acc.id)
        assert web_driver_acc["credential_mode"] == "cookie"
        assert web_driver_acc["supports_302"] is True

        r_web_strm = dl302_strm.rebuild_dl302_strm(db_session, trigger="test_web_cookie", persist_prefix_if_empty=False)
        assert r_web_strm["ok"] is True
        assert r_web_strm["generated_files"] == 1
        assert r_web_strm["reason"] is None
    finally:
        app.dependency_overrides.clear()
