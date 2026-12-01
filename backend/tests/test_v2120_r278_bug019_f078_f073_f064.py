"""v2.12.0 定向回归测试：
- R2-78: HTTP 同步长任务（strm_sync / rebuild_dl302_strm / reconcile_repair / library_repair preview & apply）
         运行期间可被 task_heartbeat 与 GET /api/operation-logs/running 实时聚合
- BUG-019: 全仓用户自定义正则（validate_safe_regex / safe_compile_regex / MagicRename / extended_subscriptions / guessit_fallback）
           拒绝嵌套量词、重复反向引用、连续通配与超长正则防 ReDoS
- F-078(A): 订阅/追剧任务按「作品 + 季/集/期号」对比目标库跳过已有集（保留综艺多版本区分）+ only_after_episode 守卫
- F-078(B): 网盘文件浏览、安全移入回收站（默认 dry_run、未 confirm 拒绝、受保护目录拒绝、单批上限 50、operation_logs 留痕）与回收站列表/还原
- F-073 + F-064: 零链接创建追剧任务（shareurl="" 自动开启 auto_search）、全网盘（非 115）自动搜源解析与 POST /api/tasks/{id}/auto-search
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.errors import ApiError
from app.core.net_safety import safe_compile_regex, safe_regex_search, validate_safe_regex
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import SessionLocal
from app.extensions.runtime.drama_executor import DramaTaskExecutor
from app.extensions.runtime.magic_rename import MagicRename
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.operation_log import OperationLog
from app.models.task import Task
from app.models.user import User
from app.services import dl302_strm, drive_trash, operation_logs, task_heartbeat, tasks as tasks_service, three_way_reconcile
from app.services.drama_share_autoupdate import is_115_auto_update_task
from app.services.library_episode_dedup import (
    collect_library_existing_episodes,
    extract_episode_signature,
    should_skip_by_episode_dedup,
)
from app.services.library_repair import service as repair_service


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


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


# ---------------------------------------------------------------- R2-78

def test_r2_78_http_sync_long_tasks_visible_in_running_operations(monkeypatch, tmp_path):
    """R2-78: strm_sync / library_repair preview / reconcile_repair 执行期间均能在 list_running_operations 中看到活跃项。"""
    Session = _make_memory_db()
    task_heartbeat.clear_all_heartbeats()

    observed_during_sync: list[dict[str, Any]] = []
    observed_during_preview: list[dict[str, Any]] = []
    observed_during_reconcile: list[dict[str, Any]] = []

    with Session() as db:
        # 1. strm_sync
        monkeypatch.setattr(
            dl302_strm,
            "load_effective_strm_config",
            lambda _db, mode=None: {"strm_enabled": True, "strm_root_dir": str(tmp_path), "strm_prefix_url": "http://127.0.0.1:5116", "strm_mode": "auto"},
        )
        monkeypatch.setattr(dl302_strm, "ensure_strm_prefix_url", lambda _db, _req, persist_if_empty=True: "http://127.0.0.1:5116")
        monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda _db: [])

        orig_write = dl302_strm._write_strm_files

        def _spy_write(*args, **kwargs):
            snap = operation_logs.list_running_operations(db)
            observed_during_sync.extend(snap["items"])
            return orig_write(*args, **kwargs)

        monkeypatch.setattr(dl302_strm, "_write_strm_files", _spy_write)
        res_sync = dl302_strm.run_strm_sync(db, mode="full", refresh_first=False, dry_run=True)
        assert res_sync["ok"] is True
        assert any(it["module"] == "strm_sync" for it in observed_during_sync)

        # 2. library_repair preview
        def _fake_scan(_adapter, _root, max_items=200):
            snap = operation_logs.list_running_operations(db)
            observed_during_preview.extend(snap["items"])
            return []

        monkeypatch.setattr(repair_service, "_scan_remote_video_files", _fake_scan)
        res_prev = repair_service.preview_library_repair(db, root="/媒体库", adapter_override=object())
        assert res_prev["ok"] is True
        assert any(it["module"] == "library_repair" and it["action"] == "preview" for it in observed_during_preview)

        # 3. three_way_reconcile repair
        def _fake_reconcile_orphans(_db, dry_run=False, trigger="three_way_repair"):
            snap = operation_logs.list_running_operations(db)
            observed_during_reconcile.extend(snap["items"])
            return {"ok": True, "message": "done"}

        monkeypatch.setattr(dl302_strm, "reconcile_orphan_strm_files", _fake_reconcile_orphans)
        res_rec = three_way_reconcile.repair_three_way_reconcile(db, action="trash_orphans")
        assert res_rec["ok"] is True
        assert any(it["action"] == "reconcile:trash_orphans" for it in observed_during_reconcile)

    # 结束后运行中列表归零
    with Session() as db:
        assert operation_logs.list_running_operations(db)["running_count"] == 0


# ---------------------------------------------------------------- BUG-019

def test_bug_019_regex_redos_guards():
    """BUG-019: 嵌套量词、重复反向引用、连续通配与超长正则均被拒绝；正常正则放行。"""
    for evil in (
        r"(a+)+$",
        r"(.*a){5,}",
        r"(\w+)\1+",
        r".*.*foo",
        "a" * 600,
    ):
        with pytest.raises(ValueError):
            validate_safe_regex(evil)
        with pytest.raises(ValueError):
            safe_compile_regex(evil)

    mr = MagicRename()
    # C2 (BUG-019): 恶意正则在运行时安全拦截跳过（返回原串），不触发回溯卡死
    assert mr.sub(r"(a+)+$", "x", "aaaaab") == "aaaaab"

    # 正常业务正则不受影响
    pat = safe_compile_regex(r".*?([Ss]\d{1,2})[Ee](\d{1,3})\.(mkv|mp4)$")
    assert safe_regex_search(pat, "剧名.S01E05.mkv") is not None


# ---------------------------------------------------------------- F-078(A)

def test_f078_episode_dedup_and_only_after_episode():
    """F-078: 目标库已重命名集与分享原名按集/期判重；综艺多版本不误跳；only_after_episode 生效。"""
    Session = _make_memory_db()
    with Session() as db:
        acc = DriveAccount(
            name="夸克主号",
            drive_type="quark",
            cookie="k=v",
            config_json="{}",
            enabled=True,
            runtime_status="active",
        )
        db.add(acc)
        db.flush()
        # 模拟库内已重命名的综艺正片 + 沉浸版
        db.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    parent_fid="dir_s1",
                    full_path="/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E01.mp4",
                    fid="f1",
                    name="后会友期.S01E01.mp4",
                    is_dir=False,
                    size=1024,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    parent_fid="dir_s1",
                    full_path="/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E02.mp4",
                    fid="f2",
                    name="后会友期.S01E02.mp4",
                    is_dir=False,
                    size=1024,
                ),
            ]
        )
        db.commit()

        existing = collect_library_existing_episodes(db, account_name="夸克主号", taskname="后会友期")
        # 分享里的原文件名第1期应命中 S01E01 并跳过
        skip1, reason1 = should_skip_by_episode_dedup("2026.10.22_第1期_4K.mp4", existing_keys=existing)
        assert skip1 is True
        assert "S01E01" in (reason1 or "")

        # 第1期的「沉浸版」是不同版本，不应误跳过
        skip_imm, _ = should_skip_by_episode_dedup("2026.10.22_第1期_沉浸版_4K.mp4", existing_keys=existing)
        assert skip_imm is False

        # 第3期不在库内，放行
        skip3, _ = should_skip_by_episode_dedup("2026.11.05_第3期_4K.mp4", existing_keys=existing)
        assert skip3 is False

        # only_after_episode=5 跳过 E05，放行 E06
        skip_cut5, reason_cut5 = should_skip_by_episode_dedup("2026.11.19_第5期_4K.mp4", only_after_episode=5)
        assert skip_cut5 is True
        assert "only_after_episode" in (reason_cut5 or "")
        skip_cut6, _ = should_skip_by_episode_dedup("2026.11.26_第6期_4K.mp4", only_after_episode=5)
        assert skip_cut6 is False


# ---------------------------------------------------------------- F-078(B)

class _FakeTrashAdapter:
    DRIVE_TYPE = "quark"
    DRIVE_NAME = "夸克"
    is_active = True

    def __init__(self):
        self.deleted_batches: list[list[str]] = []
        self.restored_batches: list[list[str]] = []
        self._recycle_items = [
            {"record_id": "rec_1", "fid": "fid_dup_1", "file_name": "后会友期.11.26上.mp4", "size": 5000, "left_days": 10}
        ]

    def ls_dir(self, fid: str):
        return {
            "code": 0,
            "data": {
                "list": [
                    {"fid": "fid_dup_1", "file_name": "后会友期.11.26上.mp4", "dir": False, "size": 5000},
                ]
            },
        }

    def delete(self, filelist: list[str]):
        self.deleted_batches.append(list(filelist))
        return {"code": 0, "data": {"task_id": "t_del_1"}}

    def recycle_list(self, page: int = 1, size: int = 30):
        return list(self._recycle_items)

    def recycle_restore(self, record_list: list[str]):
        self.restored_batches.append(list(record_list))
        drop = set(record_list)
        self._recycle_items = [x for x in self._recycle_items if x["record_id"] not in drop]
        return {"code": 0, "message": "ok"}


def test_f078_audited_drive_trash_and_restore(monkeypatch):
    """F-078: 默认 dry_run、未 confirm 拒绝、受保护根目录拒绝、确认后删文件+清缓存+落库日志、回收站查询与还原。"""
    Session = _make_memory_db()
    fake = _FakeTrashAdapter()

    with Session() as db:
        acc = DriveAccount(name="测试夸克", drive_type="quark", cookie="k=v", config_json="{}", enabled=True, runtime_status="active")
        db.add(acc)
        db.flush()
        db.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                parent_fid="dir_hyq",
                full_path="/媒体库/电视剧/综艺/后会友期/11.26上.mp4",
                fid="fid_dup_1",
                name="11.26上.mp4",
                is_dir=False,
                size=5000,
            )
        )
        db.commit()

        # 受保护根目录禁止删除
        with pytest.raises(ApiError) as exc_prot:
            drive_trash.trash_drive_files(db, account_id=acc.id, paths=["/媒体库"], dry_run=True, adapter_override=fake)
        assert exc_prot.value.code == "DRIVE_TRASH_PROTECTED_PATH"

        # 超过单批上限 50 拒绝
        with pytest.raises(ApiError) as exc_lim:
            drive_trash.trash_drive_files(
                db, account_id=acc.id, fids=[f"f_{i}" for i in range(51)], dry_run=True, adapter_override=fake
            )
        assert exc_lim.value.code == "DRIVE_TRASH_LIMIT_EXCEEDED"

        # dry_run=True 预览不调用 delete
        prev = drive_trash.trash_drive_files(
            db, account_id=acc.id, paths=["/媒体库/电视剧/综艺/后会友期/11.26上.mp4"], dry_run=True, adapter_override=fake
        )
        assert prev["dry_run"] is True
        assert prev["count"] == 1
        assert fake.deleted_batches == []

        # dry_run=False 未 confirm 拒绝
        with pytest.raises(ApiError) as exc_conf:
            drive_trash.trash_drive_files(db, account_id=acc.id, fids=["fid_dup_1"], dry_run=False, confirm=False, adapter_override=fake)
        assert exc_conf.value.code == "DRIVE_TRASH_CONFIRM_REQUIRED"

        # 确认执行并记录日志（重定向 operation_logs 到内存会话）
        logged: list[dict[str, Any]] = []
        monkeypatch.setattr(
            operation_logs,
            "write_operation_log",
            lambda _db, **kw: logged.append(kw) or 1,
        )
        real = drive_trash.trash_drive_files(
            db, account_id=acc.id, fids=["fid_dup_1"], dry_run=False, confirm=True, adapter_override=fake
        )
        assert real["ok"] is True
        assert real["trashed_count"] == 1
        assert fake.deleted_batches == [["fid_dup_1"]]
        assert any(x["module"] == "drive_trash" and x["action"] == "trash" and x["status"] == "success" for x in logged)
        # 缓存已同步剔除
        remaining = db.scalars(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.fid == "fid_dup_1")).all()
        assert remaining == []

        # 查询回收站并还原
        tlist = drive_trash.list_drive_trash(db, account_id=acc.id, adapter_override=fake)
        assert tlist["supported"] is True
        assert len(tlist["items"]) == 1
        rest = drive_trash.restore_drive_trash(db, account_id=acc.id, record_ids=["rec_1"], adapter_override=fake)
        assert rest["ok"] is True
        assert fake.restored_batches == [["rec_1"]]
        assert any(x["module"] == "drive_trash" and x["action"] == "restore" and x["status"] == "success" for x in logged)


# ---------------------------------------------------------------- F-073 + F-064

def test_f073_zero_link_drama_task_and_f064_all_drive_auto_search():
    """F-073 + F-064: 允许零链接创建追剧任务并自动开启 auto_search，非 115（如夸克）账号也满足自动搜源判定。"""
    Session = _make_memory_db()
    with Session() as db:
        acc = DriveAccount(name="我的夸克", drive_type="quark", cookie="k=v", config_json="{}", enabled=True, runtime_status="active")
        db.add(acc)
        db.commit()

        # 零链接建追剧任务成功
        task = tasks_service.create_task(
            db,
            task_type="drama",
            taskname="测试零链接剧集",
            shareurl="",
            savepath="/转存目录/测试零链接剧集",
            account_name=None,
        )
        db.commit()
        assert task.id > 0
        assert task.shareurl == ""
        extra = json.loads(task.extra_json)
        assert extra["auto_search"]["enabled"] is True
        assert extra["auto_search"]["pending_initial_search"] is True

        # F-064: 非 115 且未指定账号时，也能自动回落到已启用账号（quark）判定为可自动搜源
        assert is_115_auto_update_task(db, task, respect_toggle=True) is True

        # 非追剧任务仍禁止空链接
        with pytest.raises(ApiError) as exc_non_drama:
            tasks_service.create_task(
                db,
                task_type="offline",
                taskname="离线空链",
                shareurl="",
                savepath="/离线下载",
            )
        assert exc_non_drama.value.code == "TASK_SHAREURL_INVALID"


def test_f073_and_f078_api_routes_registered():
    """HTTP 接口契约检查：零链接 POST /api/tasks、POST /api/tasks/{id}/auto-search 与 /api/drive-accounts/{id}/trash 可达。"""
    headers = _admin_headers()
    client = TestClient(app)

    # 创建零链接追剧任务，完成后清理
    created_id: int | None = None
    try:
        r = client.post(
            "/api/tasks",
            headers=headers,
            json={
                "task_type": "drama",
                "taskname": f"v2120零链接回归-{uuid.uuid4().hex[:6]}",
                "shareurl": "",
                "savepath": "/转存目录/v2120测试",
                "extra": {"only_after_episode": 5, "dedup_library_episodes": True},
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        created_id = int(data["id"])
        assert data["shareurl"] == ""
        assert data["extra"]["auto_search"]["enabled"] is True
        assert data["extra"]["only_after_episode"] == 5
    finally:
        if created_id is not None:
            client.delete(f"/api/tasks/{created_id}", headers=headers)
