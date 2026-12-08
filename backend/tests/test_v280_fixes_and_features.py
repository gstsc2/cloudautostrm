"""v2.8.0 回归测试：R2-40 ~ R2-55 缺陷修复 + F-066 / F-067 / F-068 / F-064c-2 新功能。"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import String, Text, create_engine, inspect

from app.api.routes.overview import clear_overview_cache, run_retention_cleanup
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import SessionLocal
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.main import app
from app.models.subscriptions import DoubanSubscription, MoviePilotSubscription
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.task import Task
from app.models.user import User
from app.services import dl302_strm, resource_search, tasks as tasks_service
from app.services.drive_accounts import (
    _normalize_account_payload,
    count_account_references,
    create_drive_account,
    delete_drive_account,
    list_drive_accounts,
    update_drive_account,
)
from app.services.library_repair import service as repair_service
from app.services.resource_grouping import group_key, group_suggestions
from app.services.task_share_links import set_share_links_from_urls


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


# ==================== 1. Alembic 单 head + MySQL 8.0 DDL 校验 ====================
def test_v280_alembic_single_head_and_priority_column(tmp_path: Path) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    tmp_db = tmp_path / "empty_v280.db"
    env = dict(os.environ)
    env["DATABASE_URL"] = f"sqlite:///{tmp_db.as_posix()}"
    env["XXM_TESTING"] = "1"

    heads = subprocess.check_output(
        [sys.executable, "-m", "alembic", "heads"],
        cwd=str(backend_dir),
        env=env,
        text=True,
    ).strip()
    assert len([ln for ln in heads.splitlines() if ln.strip()]) == 1
    assert "(head)" in heads

    subprocess.check_call([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env)
    eng = create_engine(f"sqlite:///{tmp_db.as_posix()}")
    insp = inspect(eng)
    cols = {c["name"] for c in insp.get_columns("drive_accounts")}
    assert "priority" in cols
    eng.dispose()

    subprocess.check_call(
        [sys.executable, "-m", "alembic", "downgrade", "20260901_keyword_rss_tmdb_subs"],
        cwd=str(backend_dir),
        env=env,
    )
    subprocess.check_call([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env)

    # MySQL 8.0 DDL 合规检查
    tbl = Base.metadata.tables["drive_accounts"]
    indexed_cols = {col.name for idx in tbl.indexes for col in idx.columns}
    for col in tbl.columns:
        if isinstance(col.type, Text):
            assert col.server_default is None, f"drive_accounts.{col.name} 禁止 Text server_default"
        if col.name in indexed_cols and isinstance(col.type, String):
            assert col.type.length is not None and col.type.length <= 512


# ==================== 2. R2-40 library_repair _scan_remote_video_files 签名修复 ====================
def test_r2_40_library_repair_scan_remote_video_files(fake_adapter) -> None:
    fake_adapter.add_file("/电影/沙丘2/沙丘2.2024.2160p.mkv", size=2048)
    fake_adapter.add_file("/电影/沙丘2/README.txt", size=128)
    files = repair_service._scan_remote_video_files(fake_adapter, "/电影")
    assert len(files) == 1
    assert files[0]["name"] == "沙丘2.2024.2160p.mkv"


# ==================== 3. R2-41 NetSearchProvider 假绿检测修复 ====================
def test_r2_41_net_health_probe_rejects_invalid_json(monkeypatch: pytest.MonkeyPatch, db_session) -> None:
    class _FakeResp:
        status_code = 200
        text = "<html>502 Bad Gateway</html>"

        def raise_for_status(self):
            return None

        def json(self):
            raise ValueError("not json")

    rows = resource_search.ensure_default_sources(db_session)
    rows["net"].enabled = True
    db_session.commit()
    monkeypatch.setattr(resource_search.requests, "get", lambda *a, **k: _FakeResp())
    monkeypatch.setattr("app.core.net_safety.validate_outbound_url", lambda url, **k: url)
    res = resource_search.probe_resource_search_health(db_session)
    net_item = next(s for s in res["sources"] if s["key"] == "net")
    assert net_item["ok"] is False
    assert "JSON" in str(net_item.get("error") or "")


# ==================== 4. R2-43 STRM 增量计数不归零 ====================
def test_r2_43_strm_refresh_passes_trigger_strm_false(monkeypatch: pytest.MonkeyPatch, db_session) -> None:
    from types import SimpleNamespace
    from app.services.media_post import strm as strm_mod

    captured: dict[str, object] = {}

    def _fake_refresh(account_id, **kwargs):
        captured["trigger_strm"] = kwargs.get("trigger_strm")
        return {"ok": True, "scanned_dirs": 1, "cached_items": 2}

    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
        _fake_refresh,
    )
    acc = DriveAccount(name="strm_acc_1", drive_type="quark", cookie="k=1", enabled=True)
    src = MonitorSource(name="strm_src_1", account_name="strm_acc_1", dir_path="/电影", enabled=True)
    db_session.add_all([acc, src])
    db_session.commit()
    fake_task = SimpleNamespace(source_id=src.id, action_type="move", target_root="/电影")
    fake_items = [SimpleNamespace(status="applied", target_dir="沙丘2")]
    strm_mod._refresh_target_lsdir_cache_if_needed(db_session, task=fake_task, items=fake_items, log=[])
    assert captured.get("trigger_strm") is False


# ==================== 5. R2-44 / R2-46 / R2-47 / R2-48 天翼认证与局部更新保护 ====================
def test_r2_44_46_47_48_cloud189_auth_and_partial_config() -> None:
    import json

    # R2-46: 部分字段更新保留未提交的敏感凭据
    existing = {"username": "13800138000", "password": "secret-password", "cookie": "SSON=real_token", "root_path": "/媒体库"}
    merged, _cookie = _normalize_account_payload(
        "cloud189",
        {"root_path": "/新媒体库", "password": "****"},
        None,
        current_config_json=json.dumps(existing, ensure_ascii=False),
        current_cookie=existing["cookie"],
    )
    assert merged["username"] == "13800138000"
    assert merged["password"] == "secret-password"
    assert merged["cookie"] == "SSON=real_token"
    assert merged["root_path"] == "/新媒体库"

    # 显式传空字符串则清空
    cleared, _ = _normalize_account_payload(
        "cloud189",
        {"cookie": ""},
        None,
        current_config_json=json.dumps(existing, ensure_ascii=False),
        current_cookie=existing["cookie"],
    )
    assert cleared.get("cookie", "") == ""

    # R2-44: 脱敏占位 cookie 不得阻塞密码登录
    adapter_masked = Cloud189Adapter(cookie="****")
    assert adapter_masked._has_valid_unmasked_cookie_creds() is False

    # R2-48: 扫码有效 SSON cookie 登录时，先取 _get_logined_infos，再用隔离会话补换 token，绝不清空主会话
    adapter = Cloud189Adapter(
        cookie="SSON=valid_cookie_xyz",
        config={"SSON": "valid_cookie_xyz", "username": "u1", "password": "p1"},
    )
    adapter._login_by_cookie = lambda: True  # type: ignore[method-assign]
    adapter._get_logined_infos = lambda: {"res_code": 0, "userId": "123456", "loginName": "demo@189.cn"}  # type: ignore[method-assign]
    def _fake_supplement(stage=""):
        adapter.last_token_pending = True
        return False

    adapter._ensure_open_tokens_after_login = _fake_supplement  # type: ignore[method-assign]
    ok = adapter.init()
    assert ok is True
    assert adapter.is_active is True
    assert adapter.last_token_pending is True
    assert "SSON=valid_cookie_xyz" in adapter.cookie

    # R2-44: _check_cookie_login_ok 拒绝空 userId / 非零 res_code
    adapter_bad = Cloud189Adapter(cookie="SSON=expired")
    adapter_bad._get_logined_infos = lambda: {"res_code": 1001, "userId": ""}  # type: ignore[method-assign]
    assert adapter_bad._check_cookie_login_ok() is False


# ==================== 6. R2-49 账号改名级联 & 删除引用保护 ====================
def test_r2_49_account_rename_cascade_and_delete_protection(db_session) -> None:
    acc = create_drive_account(
        db_session,
        name="quark_old",
        drive_type="quark",
        cookie="k=v",
        priority=10,
    )
    src = MonitorSource(name="src1", account_name="quark_old", dir_path="/in", enabled=True)
    task = Task(
        task_uid="uid-r249-1",
        taskname="追剧1",
        shareurl="https://pan.quark.cn/s/abc123",
        savepath="/tv",
        task_type="drama",
        account_name="quark_old",
        enabled=True,
    )
    douban = DoubanSubscription(
        name="豆瓣1",
        main_category="tv",
        sub_category="hot",
        target_account_name="quark_old",
        enabled=True,
    )
    mp = MoviePilotSubscription(title="MP1", target_account_name="quark_old", state="active")
    cache_row = DriveAccountLsdirCache(
        account_id=acc.id,
        full_path="/in/a.mkv",
        name="a.mkv",
        fid="fid1",
        is_dir=False,
    )
    db_session.add_all([src, task, douban, mp, cache_row])
    db_session.commit()

    # 引用统计（v2.42.0 起补充统计“监控整理任务”）
    refs = count_account_references(db_session, "quark_old")
    assert refs == {
        "监控源": 1,
        "监控整理任务": 0,
        "追剧任务": 1,
        "豆瓣订阅": 1,
        "MoviePilot 订阅": 1,
    }

    # 改名级联
    updated = update_drive_account(db_session, acc.id, name="quark_new")
    db_session.commit()
    assert updated.name == "quark_new"
    refs_updated = getattr(updated, "_refs_updated", {})
    assert {k: v for k, v in refs_updated.items() if v} == {k: v for k, v in refs.items() if v}
    db_session.refresh(src)
    db_session.refresh(task)
    db_session.refresh(douban)
    db_session.refresh(mp)
    assert src.account_name == "quark_new"
    assert task.account_name == "quark_new"
    assert douban.target_account_name == "quark_new"
    assert mp.target_account_name == "quark_new"

    # 未 force 删除 → 409 DRIVE_ACCOUNT_IN_USE
    with pytest.raises(Exception) as exc_info:
        delete_drive_account(db_session, acc.id, force=False)
    assert getattr(exc_info.value, "http_status", None) == 409
    assert getattr(exc_info.value, "code", None) == "DRIVE_ACCOUNT_IN_USE"

    # force=True 删除 → 停用引用对象 + 清理 lsdir 缓存 + 不删除业务任务
    res = delete_drive_account(db_session, acc.id, force=True)
    db_session.commit()
    assert res["disabled"].get("追剧任务") == 1
    assert res["disabled"].get("监控源") == 1
    db_session.refresh(src)
    db_session.refresh(task)
    assert src.enabled is False
    assert task.enabled is False
    assert db_session.query(DriveAccountLsdirCache).filter_by(account_id=acc.id).count() == 0


# ==================== 7. R2-50 任务 shareurl 防重复创建 + F-067 磁力离线 ====================
def test_r2_50_duplicate_task_guard_and_f067_magnet_offline(db_session) -> None:
    t1 = tasks_service.create_task(
        db_session,
        taskname="剧集A",
        shareurl="https://pan.quark.cn/s/dup999",
        savepath="/tv/A",
        task_type="drama",
    )
    db_session.commit()
    assert t1.id > 0

    # 重复 shareurl + task_type 拦截 409
    with pytest.raises(Exception) as exc_info:
        tasks_service.create_task(
            db_session,
            taskname="剧集A重复",
            shareurl="https://pan.quark.cn/s/dup999",
            savepath="/tv/A2",
            task_type="drama",
        )
    assert getattr(exc_info.value, "http_status", None) == 409
    assert getattr(exc_info.value, "code", None) == "TASK_DUPLICATE_SHAREURL"

    # force=True 放行
    t2 = tasks_service.create_task(
        db_session,
        taskname="剧集A强建",
        shareurl="https://pan.quark.cn/s/dup999",
        savepath="/tv/A2",
        task_type="drama",
        force=True,
    )
    assert t2.id != t1.id

    # F-067: magnet URL 检测 & 离线任务骨架
    magnet_url = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    assert AdapterRegistry.detect_drive_type(magnet_url) == "magnet"
    assert Cloud115Adapter.supports_offline is True

    # 追剧任务拒绝 magnet
    with pytest.raises(Exception) as exc_bad:
        tasks_service.create_task(
            db_session,
            taskname="非法磁力追剧",
            shareurl=magnet_url,
            savepath="/tv",
            task_type="drama",
        )
    assert getattr(exc_bad.value, "http_status", None) == 400

    # 离线任务接受 magnet
    t_off = tasks_service.create_task(
        db_session,
        taskname="115磁力离线",
        shareurl=magnet_url,
        savepath="/offline",
        task_type="offline",
    )
    assert t_off.task_type == "offline"


# ==================== 8. F-066 账号优先级排序 + 跨网盘同内容聚合 + 跨网盘备用链接 ====================
def test_f066_priority_grouping_and_cross_drive_backup(db_session) -> None:
    a_low = create_drive_account(db_session, name="c189_low", drive_type="cloud189", cookie="k=1", priority=200)
    a_high = create_drive_account(db_session, name="quark_high", drive_type="quark", cookie="k=2", priority=5)
    db_session.commit()

    ordered = list_drive_accounts(db_session)
    assert ordered[0].id == a_high.id
    assert ordered[1].id == a_low.id

    # 跨网盘同内容聚合：夸克 priority=5 应排主条目，天翼 priority=200 进入 alternatives
    items = [
        {"taskname": "人生切割术 S02E08 2160p", "shareurl": "https://cloud.189.cn/t/aaa", "drive_type": "cloud189", "source": "pansou"},
        {"taskname": "人生切割术 S02E08 4K", "shareurl": "https://pan.quark.cn/s/bbb", "drive_type": "quark", "source": "cloudsaver"},
    ]
    assert group_key(items[0]) == group_key(items[1])
    grouped = group_suggestions(
        items,
        {
            "cloud189": {"id": a_low.id, "name": a_low.name, "priority": 200, "is_default": False},
            "quark": {"id": a_high.id, "name": a_high.name, "priority": 5, "is_default": True},
        },
    )
    assert len(grouped) == 1
    assert grouped[0]["drive_type"] == "quark"
    assert grouped[0]["priority"] == 5
    assert grouped[0]["group_size"] == 2
    assert len(grouped[0]["alternatives"]) == 1
    assert grouped[0]["alternatives"][0]["drive_type"] == "cloud189"

    # 跨网盘备用分享链接不再抛 TASK_SHAREURLS_DRIVE_TYPE_MISMATCH
    cross_task = Task(
        task_uid="uid-cross-1",
        taskname="跨网盘备用测试",
        shareurl="https://pan.quark.cn/s/main123",
        savepath="/tv/cross",
        task_type="drama",
    )
    db_session.add(cross_task)
    db_session.flush()
    links = set_share_links_from_urls(
        db_session,
        cross_task,
        ["https://pan.quark.cn/s/main123", "https://cloud.189.cn/t/backup456"],
    )
    assert len(links) == 2


# ==================== 9. R2-51 搜索缓存 + 源级熔断器 ====================
def test_r2_51_search_cache_and_circuit_breaker(monkeypatch: pytest.MonkeyPatch, db_session) -> None:
    from app.services.resource_search_providers import ProviderResult

    resource_search._SUGGESTIONS_CACHE.clear()
    resource_search.reset_search_circuit_breakers()

    create_drive_account(db_session, name="q_cache_1", drive_type="quark", cookie="k=1", priority=10)
    rows = resource_search.ensure_default_sources(db_session)
    rows["net"].enabled = True
    db_session.commit()

    call_count = {"n": 0}

    class _MockProvider:
        key = "net"
        display_name = "MockNet"

        def search(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
            call_count["n"] += 1
            return ProviderResult(
                items=[
                    {
                        "taskname": f"{keyword} S01E01",
                        "shareurl": "https://pan.quark.cn/s/cache1",
                        "source": "net",
                        "source_key": "net",
                    }
                ]
            )

    monkeypatch.setattr(resource_search, "iter_providers", lambda: [_MockProvider()])
    items1, _fb1, _msg1 = resource_search.fetch_task_suggestions(db_session, keyword="三体", deep=0)
    items2, _fb2, msg2 = resource_search.fetch_task_suggestions(db_session, keyword="三体", deep=0)
    assert len(items1) == 1
    assert len(items2) == 1
    assert call_count["n"] == 1
    assert "缓存" in str(msg2 or "")

    # 熔断器：连续 3 次失败后跳过源
    resource_search._SUGGESTIONS_CACHE.clear()
    fail_calls = {"n": 0}

    class _FailProvider:
        key = "net"
        display_name = "MockNet"

        def search(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
            fail_calls["n"] += 1
            return ProviderResult(error="502 Bad Gateway")

    monkeypatch.setattr(resource_search, "iter_providers", lambda: [_FailProvider()])
    for _ in range(4):
        resource_search.fetch_task_suggestions(db_session, keyword="断路测试", deep=0)
    assert fail_calls["n"] == 3


# ==================== 10. R2-52 孤儿 STRM 移入 .trash/ 不硬删 ====================
def test_r2_52_orphan_strm_reconcile_moves_to_trash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_session) -> None:
    strm_root = tmp_path / "strm"
    (strm_root / "movies").mkdir(parents=True)
    keep_file = strm_root / "movies" / "keep.strm"
    orphan_file = strm_root / "movies" / "orphan.strm"
    keep_file.write_text("http://127.0.0.1/dl/auto/keep.mkv\n", encoding="utf-8")
    orphan_file.write_text("http://127.0.0.1/dl/auto/orphan.mkv\n", encoding="utf-8")
    (strm_root / f"{dl302_strm._MANIFEST_PREFIX}auto.json").write_text(
        '["movies/keep.strm","movies/orphan.strm"]',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda db: {"strm_enabled": True, "strm_root_dir": str(strm_root), "strm_mode": "auto", "strm_prefix_url": "http://127.0.0.1"},
    )
    monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda db: [])
    monkeypatch.setattr(dl302_strm, "build_auto_strm_tree", lambda db, accs, pfx, cfg: ({"movies/keep.strm": "http://127.0.0.1/dl/auto/keep.mkv"}, {}))

    res = dl302_strm.reconcile_orphan_strm_files(db_session, dry_run=False, trigger="test")
    assert res["ok"] is True
    assert res["orphan_count"] == 1
    assert res["trashed_count"] == 1
    assert keep_file.exists()
    assert not orphan_file.exists()
    trashed = list((strm_root / ".trash").rglob("orphan.strm"))
    assert len(trashed) == 1


# ==================== 11. R2-53 保留期清理保护 planned 记录 ====================
def test_r2_53_retention_cleanup_preserves_planned(db_session) -> None:
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    old_dt = now_naive - timedelta(days=200)
    src = MonitorSource(name="m_clean", account_name="acc", dir_path="/in", enabled=True)
    db_session.add(src)
    db_session.flush()
    db_session.add(OperationLog(module="test", action="old", status="success", summary="old", started_at=old_dt))
    db_session.add(OperationLog(module="test", action="new", status="success", summary="new", started_at=now_naive))
    db_session.add(MonitorFileRecord(source_id=src.id, fid="f_done", name="a.mkv", rel_path="/a.mkv", status="applied", updated_at=old_dt))
    db_session.add(MonitorFileRecord(source_id=src.id, fid="f_plan", name="b.mkv", rel_path="/b.mkv", status="planned", updated_at=old_dt))
    db_session.commit()

    res = run_retention_cleanup(db_session, operation_logs_retention_days=90, monitor_file_records_retention_days=180)
    db_session.commit()
    assert res["deleted_operation_logs"] == 1
    assert res["deleted_monitor_file_records"] == 1
    remaining_fids = [r.fid for r in db_session.query(MonitorFileRecord).all()]
    assert remaining_fids == ["f_plan"]


# ==================== 12. R2-55 AST 检查零无 timeout requests 调用 ====================
def test_r2_55_no_requests_without_timeout() -> None:
    app_root = Path(__file__).resolve().parents[1] / "app"
    missing: list[str] = []
    http_methods = {"get", "post", "put", "delete", "patch", "head", "options", "request"}
    for py_file in app_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in http_methods and isinstance(node.func.value, ast.Name) and node.func.value.id == "requests":
                    kw_names = {kw.arg for kw in node.keywords}
                    if "timeout" not in kw_names:
                        missing.append(f"{py_file.relative_to(app_root)}:{node.lineno}")
    assert missing == [], f"发现缺少 timeout 的 requests 调用: {missing}"


# ==================== 13. F-068 /api/system/overview & R2-53 /api/system/db-size & F-064c-2 TMDB 筛选 ====================
def test_f068_overview_and_f064c2_tmdb_discover(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_overview_cache()
    headers = _admin_headers()
    client = TestClient(app)

    r1 = client.get("/api/system/overview?hours=24", headers=headers)
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    from app.core.version import APP_VERSION

    assert d1["cached"] is False
    assert d1["health"]["version"] == APP_VERSION
    assert {"accounts", "sources", "organize", "oplogs", "strm", "resource_search", "storage", "queue"}.issubset(d1.keys())

    r2 = client.get("/api/system/overview?hours=24", headers=headers)
    assert r2.status_code == 200
    assert r2.json()["cached"] is True

    r_db = client.get("/api/system/db-size", headers=headers)
    assert r_db.status_code == 200
    assert "tables" in r_db.json()

    # F-064c-2: TMDB discover 接收多维筛选参数，并在 upcoming 忽略不适用参数
    from app.api.routes import media_discovery as md_route

    captured_kwargs: dict[str, object] = {}

    def _fake_tmdb_discover(db, **kwargs):
        captured_kwargs.update(kwargs)
        return (
            True,
            [],
            1,
            1,
            0,
            {"year_from": kwargs.get("year_from"), "ignored": ["year_from"] if kwargs.get("kind") == "upcoming" else []},
        )

    monkeypatch.setattr(md_route, "tmdb_discover", _fake_tmdb_discover)
    r_disc = client.get(
        "/api/media/tmdb/discover?kind=upcoming&type=movie&year_from=2024&language=ja&genres=18,878&genre_mode=and&min_vote=7.5",
        headers=headers,
    )
    assert r_disc.status_code == 200, r_disc.text
    body = r_disc.json()
    assert captured_kwargs.get("genres") == [18, 878]
    assert captured_kwargs.get("genre_mode") == "and"
    assert captured_kwargs.get("min_vote") == 7.5
    assert body["applied_filters"]["year_from"] == 2024
    assert "year_from" in body["applied_filters"]["ignored"]
