"""v2.60.0 Stage 1 隔离库回归测试：
1. 按云盘账号自定义「整理冗余区」目录（零迁移 SystemConfig）：
   - 默认关闭零影响；
   - 开启后强制接管同账号全部整理任务，未配置账号回退默认/任务原配置；
   - 强校验（MONITOR_REDUNDANT_PATH_INVALID）：拒绝 /、..、相对路径、控制字符、系统保留路径及与源/目标重叠嵌套；
   - 运行期二次复核（resolve_effective_redundant_root & applier.execute_item）阻断自循环；
   - 四方联动：drive_trash 防误删、library_dedup 排除、library_episode_dedup 排除防洗版误判、backup_restore 声明式往返；
   - API 路由 GET/PUT /api/monitor-organize/redundant/settings + 审计日志；
2. operation_logs 动态模块中文标签映射与下拉枚举。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.errors import ApiError
from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.audit_log import AuditLog
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.services import (
    audit as audit_svc,
    backup_restore,
    drive_trash,
    library_dedup,
    library_episode_dedup,
    operation_logs,
)
from app.services.monitor_organize import applier, redundant as redundant_service


def _make_isolated_db(tmp_path: Path, name: str = "v2600_s1.db") -> tuple[Any, sessionmaker[Session]]:
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionMaker


def _grant_user_perms(db: Session, *, username: str, perms: list[str]) -> User:
    role = Role(name=f"role_{username}", description=username)
    db.add(role)
    for code in perms:
        p = db.scalars(select(Permission).where(Permission.code == code)).first()
        if p is None:
            p = Permission(code=code, name=code)
            db.add(p)
            db.flush()
        role.permissions.append(p)
    user = User(username=username, email=f"{username}@local.test", hashed_password="x", is_active=True)
    user.roles.append(role)
    db.add(user)
    db.flush()
    return user


def _seed_user_and_accounts(db: Session) -> tuple[User, DriveAccount, DriveAccount]:
    user = _grant_user_perms(db, username="s1_admin", perms=[TASK_READ, TASK_WRITE])
    acc1 = DriveAccount(name="quark_main", drive_type="quark", cookie="c=1", enabled=True, priority=10)
    acc2 = DriveAccount(name="c115_sub", drive_type="115", cookie="UID=1_A1; CID=2; SEID=3", enabled=True, priority=5)
    db.add_all([acc1, acc2])
    db.flush()
    return user, acc1, acc2


def _make_auth_header(user_id: int, perms: list[str]) -> dict[str, str]:
    tok = create_access_token(subject=str(user_id), permissions=perms)
    return {"Authorization": f"Bearer {tok}"}


def test_redundant_default_off_and_force_override_per_account(tmp_path: Path) -> None:
    eng, Sess = _make_isolated_db(tmp_path, "override.db")
    try:
        with Sess() as db:
            _u, acc1, acc2 = _seed_user_and_accounts(db)
            db.commit()

            # 1. 默认 custom_enabled=False：沿用任务自身配置或默认推导 /冗余
            cfg0 = redundant_service.get_account_redundant_settings(db)
            assert cfg0["custom_enabled"] is False
            assert cfg0["accounts"] == {}
            assert (
                redundant_service.resolve_effective_redundant_root(
                    db, acc1.id, "/任务自定义冗余", "/媒体库"
                )
                == "/任务自定义冗余"
            )
            assert (
                redundant_service.resolve_effective_redundant_root(db, acc1.id, "", "/影视/媒体库")
                == "/影视/冗余"
            )

            # 2. 开启 custom_enabled=True 且仅配置 acc1 -> 强制接管 acc1 全部整理任务，acc2 回退原逻辑
            saved = redundant_service.save_account_redundant_settings(
                db,
                custom_enabled=True,
                accounts={str(acc1.id): "/隔离区/洗版冗余/"},
            )
            db.commit()
            assert saved["custom_enabled"] is True
            assert saved["accounts"] == {str(acc1.id): "/隔离区/洗版冗余"}

            # acc1 即使单任务填了 "/旧任务冗余"，也被账号自定义路径强制接管
            assert (
                redundant_service.resolve_effective_redundant_root(
                    db, acc1.id, "/旧任务冗余", "/媒体库", source_root="/转存目录", validate=True
                )
                == "/隔离区/洗版冗余"
            )
            # acc2 未配置自定义路径，继续沿用任务原值或默认 /冗余
            assert (
                redundant_service.resolve_effective_redundant_root(
                    db, acc2.id, "/任务原冗余", "/媒体库", source_root="/转存目录", validate=True
                )
                == "/任务原冗余"
            )
            assert (
                redundant_service.resolve_effective_redundant_root(
                    db, acc2.id, "", "/媒体库", source_root="/转存目录", validate=True
                )
                == "/冗余"
            )

            # 关闭总开关后，所有账号立即回退原逻辑（但已保存路径不丢失）
            saved_off = redundant_service.save_account_redundant_settings(
                db,
                custom_enabled=False,
                accounts={str(acc1.id): "/隔离区/洗版冗余"},
            )
            db.commit()
            assert saved_off["custom_enabled"] is False
            assert saved_off["accounts"] == {str(acc1.id): "/隔离区/洗版冗余"}
            assert (
                redundant_service.resolve_effective_redundant_root(
                    db, acc1.id, "/旧任务冗余", "/媒体库"
                )
                == "/旧任务冗余"
            )
    finally:
        eng.dispose()


def test_redundant_settings_api_validation_and_conflict_rejection(tmp_path: Path) -> None:
    eng, Sess = _make_isolated_db(tmp_path, "api_validation.db")
    try:
        with Sess() as db:
            user, acc1, _acc2 = _seed_user_and_accounts(db)
            user_ro = _grant_user_perms(db, username="s1_reader", perms=[TASK_READ])
            src = MonitorSource(
                name="夸克转存源",
                source_type="account",
                account_name=acc1.name,
                dir_path="/下载入库/待整理",
                enabled=True,
            )
            db.add(src)
            db.flush()
            task = MonitorOrganizeTask(
                name="夸克整理任务",
                source_id=src.id,
                target_root="/影视库/剧集",
                conflict_policy="redundant",
                enabled=True,
            )
            db.add(task)
            db.commit()
            uid = int(user.id)
            uid_ro = int(user_ro.id)
            acc1_id = int(acc1.id)

        def _override_get_db():
            with Sess() as s:
                yield s

        app.dependency_overrides[get_db] = _override_get_db
        try:
            client = TestClient(app)
            hdr_rw = _make_auth_header(uid, [TASK_READ, TASK_WRITE])
            hdr_ro = _make_auth_header(uid_ro, [TASK_READ])

            # GET 只读权限可用
            r_get = client.get("/api/monitor-organize/redundant/settings", headers=hdr_ro)
            assert r_get.status_code == 200
            assert r_get.json()["custom_enabled"] is False
            assert len(r_get.json()["account_items"]) == 2

            # 只读权限 PUT 被 403 拒绝
            r_ro = client.put(
                "/api/monitor-organize/redundant/settings",
                headers=hdr_ro,
                json={"custom_enabled": True, "accounts": {str(acc1_id): "/隔离区/冗余"}},
            )
            assert r_ro.status_code == 403

            # 非法路径全部 400 + MONITOR_REDUNDANT_PATH_INVALID
            bad_paths = [
                "/",
                "相对路径/冗余",
                "/隔离区/../逃逸",
                "/隔离区/./点段",
                "/隔离区/\x00空字节",
                "/隔离区/\n换行",
                "/媒体库",
                "/媒体库/子目录",
                "/转存目录",
                "/_回收",
                "/.trash",
                "/etc/passwd",
                # 与 MonitorSource.dir_path 重叠 / 互为父子
                "/下载入库/待整理",
                "/下载入库/待整理/子目录",
                "/下载入库",
                # 与 MonitorOrganizeTask.target_root 重叠 / 互为父子
                "/影视库/剧集",
                "/影视库/剧集/国产",
                "/影视库",
            ]
            for bad in bad_paths:
                r_bad = client.put(
                    "/api/monitor-organize/redundant/settings",
                    headers=hdr_rw,
                    json={"custom_enabled": True, "accounts": {str(acc1_id): bad}},
                )
                assert r_bad.status_code == 400, f"expected 400 for {bad!r}, got {r_bad.status_code}: {r_bad.text}"
                body = r_bad.json()
                assert body.get("code") == "MONITOR_REDUNDANT_PATH_INVALID", body

            # 合法路径保存成功并落审计日志
            r_ok = client.put(
                "/api/monitor-organize/redundant/settings",
                headers=hdr_rw,
                json={"custom_enabled": True, "accounts": {str(acc1_id): "/隔离区/旧版副本"}},
            )
            assert r_ok.status_code == 200, r_ok.text
            data = r_ok.json()
            assert data["custom_enabled"] is True
            assert data["accounts"] == {str(acc1_id): "/隔离区/旧版副本"}

            with Sess() as db:
                audit_row = db.scalars(
                    select(AuditLog).where(AuditLog.action == "monitor_organize.redundant.settings.update")
                ).first()
                assert audit_row is not None
                assert audit_svc.action_label("monitor_organize.redundant.settings.update") == "更新整理冗余区目录配置"
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        eng.dispose()


def test_runtime_revalidation_blocks_self_loop_and_moves_valid_dir(tmp_path: Path) -> None:
    eng, Sess = _make_isolated_db(tmp_path, "runtime_reval.db")
    try:
        with Sess() as db:
            _u, acc1, _acc2 = _seed_user_and_accounts(db)
            redundant_service.save_account_redundant_settings(
                db,
                custom_enabled=True,
                accounts={str(acc1.id): "/隔离区/洗版冗余"},
            )
            db.commit()

            # 先配置了 /隔离区/洗版冗余，后来运行期某个任务把源目录改到了 /隔离区 -> 二次复核阻断自循环
            with pytest.raises(ValueError, match="不得与源扫描目录"):
                redundant_service.resolve_effective_redundant_root(
                    db,
                    acc1.id,
                    "/冗余",
                    "/影视库",
                    source_root="/隔离区",
                    local=False,
                    validate=True,
                )

        # applier.execute_item 运行期直接二次复核：冲突时直接 skipped 且零 move_files 调用
        move_calls: list[tuple[list[str], str]] = []
        mkdir_calls: list[str] = []

        class _FakeCloudAdapter:
            DRIVE_TYPE = "quark"
            supports_move = True

            def __init__(self) -> None:
                self.dirs: dict[str, str] = {"/": "0"}

            def get_fids(self, paths):
                out = []
                for p in paths:
                    norm = "/" + str(p or "").strip().strip("/") if str(p or "").strip("/") else "/"
                    if norm in self.dirs:
                        out.append({"file_path": norm, "fid": self.dirs[norm]})
                return out

            def ls_dir(self, fid):
                return {"code": 0, "data": {"list": []}}

            def mkdir(self, path):
                norm = "/" + str(path or "").strip().strip("/")
                mkdir_calls.append(norm)
                fid = f"dir_{len(self.dirs)}"
                self.dirs[norm] = fid
                return {"code": 0, "data": {"fid": fid}}

            def rename(self, fid, new_name):
                return {"code": 0, "data": {"fid": fid}}

            def move_files(self, fids, target_dir_fid):
                move_calls.append((list(fids), str(target_dir_fid)))
                return {"code": 0}

        ad = _FakeCloudAdapter()
        blocked = applier.execute_item(
            ad,
            fid="fid_1",
            origin_name="Test.S01E01.mkv",
            target_name="Test.S01E01.mkv",
            rel_dir="Test/Season 1",
            target_root="/隔离区",
            conflict_policy="redundant",
            dry_run=False,
            redundant_root="/隔离区/洗版冗余",
            force_redundant=True,
            source_root="/下载目录",
        )
        assert blocked.status == "skipped"
        assert "安全拦截" in blocked.message
        assert move_calls == []

        # 合法自定义路径则自动逐级创建目录并移入
        ok_out = applier.execute_item(
            ad,
            fid="fid_2",
            origin_name="Test.S01E01.mkv",
            target_name="Test.S01E01.mkv",
            rel_dir="",
            target_root="/影视库",
            conflict_policy="redundant",
            dry_run=False,
            redundant_root="/隔离区/洗版冗余",
            redundant_layout="flat",
            force_redundant=True,
            source_root="/下载目录",
        )
        assert ok_out.status == "redundant"
        assert ok_out.dest_path and ok_out.dest_path.startswith("/隔离区/洗版冗余/")
        assert len(move_calls) == 1
        assert any("隔离区" in m for m in mkdir_calls)
    finally:
        eng.dispose()


def test_four_way_integration_trash_dedup_episode_and_backup(tmp_path: Path) -> None:
    eng, Sess = _make_isolated_db(tmp_path, "four_way.db")
    try:
        with Sess() as db:
            _u, acc1, acc2 = _seed_user_and_accounts(db)
            redundant_service.save_account_redundant_settings(
                db,
                custom_enabled=True,
                accounts={str(acc1.id): "/自定义隔离/旧版"},
            )
            now = datetime.now(timezone.utc)
            # 1) drive_trash: 保护自定义冗余根目录，拒绝直接删除
            row_red_root = DriveAccountLsdirCache(
                account_id=acc1.id,
                drive_type="quark",
                fid="fid_red_root",
                full_path="/自定义隔离/旧版",
                name="旧版",
                is_dir=True,
                size=0,
                scanned_at=now,
            )
            # 2) library_dedup: 同哈希文件一份在正片库、一份在自定义冗余目录 -> 去重扫描必须跳过冗余区
            row_lib_a = DriveAccountLsdirCache(
                account_id=acc1.id,
                drive_type="quark",
                fid="fid_lib_a",
                full_path="/影视库/庆余年 (2024)/Season 1/庆余年.S01E01.2160p.mkv",
                name="庆余年.S01E01.2160p.mkv",
                is_dir=False,
                size=2_500_000_000,
                content_hash="abcdef0123456789abcdef0123456789",
                scanned_at=now,
            )
            row_red_dup = DriveAccountLsdirCache(
                account_id=acc1.id,
                drive_type="quark",
                fid="fid_red_dup",
                full_path="/自定义隔离/旧版/2026-12/庆余年.S01E01.1080p.mkv",
                name="庆余年.S01E01.1080p.mkv",
                is_dir=False,
                size=2_500_000_000,
                content_hash="abcdef0123456789abcdef0123456789",
                scanned_at=now,
            )
            # 3) library_episode_dedup: 仅存在于自定义冗余区的 S01E02 不得被当成在库正片
            row_red_ep2 = DriveAccountLsdirCache(
                account_id=acc1.id,
                drive_type="quark",
                fid="fid_red_ep2",
                full_path="/自定义隔离/旧版/2026-12/庆余年 (2024)/庆余年.S01E02.1080p.mkv",
                name="庆余年.S01E02.1080p.mkv",
                is_dir=False,
                size=1_200_000_000,
                scanned_at=now,
            )
            # 同名目录前缀碰撞测试：/自定义隔离/旧版2 不应被误判在 /自定义隔离/旧版 内
            row_sibling_ep3 = DriveAccountLsdirCache(
                account_id=acc1.id,
                drive_type="quark",
                fid="fid_sib_ep3",
                full_path="/自定义隔离/旧版2/庆余年 (2024)/庆余年.S01E03.1080p.mkv",
                name="庆余年.S01E03.1080p.mkv",
                is_dir=False,
                size=1_200_000_000,
                scanned_at=now,
            )
            # acc2 未配置自定义路径，其 /自定义隔离/旧版 下的 S01E04 不受 acc1 规则影响
            row_acc2_ep4 = DriveAccountLsdirCache(
                account_id=acc2.id,
                drive_type="115",
                fid="fid_acc2_ep4",
                full_path="/自定义隔离/旧版/庆余年 (2024)/庆余年.S01E04.1080p.mkv",
                name="庆余年.S01E04.1080p.mkv",
                is_dir=False,
                size=1_200_000_000,
                scanned_at=now,
            )
            src = MonitorSource(
                name="夸克源",
                source_type="account",
                account_name=acc1.name,
                dir_path="/待整理",
                enabled=True,
            )
            db.add_all([row_red_root, row_lib_a, row_red_dup, row_red_ep2, row_sibling_ep3, row_acc2_ep4, src])
            db.flush()
            rec_red_ep5 = MonitorFileRecord(
                source_id=src.id,
                fid="fid_ep5",
                name="庆余年.S01E05.720p.mkv",
                rel_path="庆余年.S01E05.720p.mkv",
                dest_path="/自定义隔离/旧版/庆余年 (2024)/庆余年.S01E05.720p.mkv",
                size=900_000_000,
                status="applied",
                processed_at=now,
            )
            db.add(rec_red_ep5)
            db.commit()

            class _DummyTrashAdapter:
                DRIVE_TYPE = "quark"
                delete_semantics = "recycle"
                supports_move = True

                def delete(self, fids):
                    return {"code": 0}

            # drive_trash 拦截自定义冗余根目录（路径与 fid 双入口）
            with pytest.raises(ApiError) as ei1:
                drive_trash.trash_drive_files(
                    db,
                    account_id=acc1.id,
                    paths=["/自定义隔离/旧版"],
                    adapter_override=_DummyTrashAdapter(),
                )
            assert ei1.value.code == "DRIVE_TRASH_PROTECTED_PATH"

            with pytest.raises(ApiError) as ei2:
                drive_trash.trash_drive_files(
                    db,
                    account_id=acc1.id,
                    fids=["fid_red_root"],
                    adapter_override=_DummyTrashAdapter(),
                )
            assert ei2.value.code == "DRIVE_TRASH_PROTECTED_PATH"

            # library_dedup 扫描排除自定义冗余区，0 组误报
            scan_res = library_dedup.scan_duplicate_cloud_media(db, account_id=acc1.id, mode="both")
            assert scan_res["total_groups"] == 0

            # library_dedup 执行阶段强拦截：禁止用冗余区项做保留或删除
            with pytest.raises(ApiError) as ei3:
                library_dedup._validate_dedup_delete_plan(
                    db,
                    groups=[{"account_id": acc1.id, "keep_id": row_lib_a.id, "delete_ids": [row_red_dup.id]}],
                )
            assert ei3.value.code == "LIBRARY_DEDUP_SAFETY_BLOCKED"

            # library_episode_dedup：排除 acc1 自定义冗余区（S01E02 & MonitorFileRecord S01E05），保留正片 S01E01 & 兄弟路径 S01E03
            detailed = library_episode_dedup.collect_library_existing_episodes_detailed(
                db,
                account_name=acc1.name,
                taskname="庆余年",
                media_type="tv",
            )
            assert "S01E01" in detailed
            assert "S01E03" in detailed
            assert "S01E02" not in detailed
            assert "S01E05" not in detailed

            existing_keys = library_episode_dedup.collect_library_existing_episodes(
                db,
                account_name=acc1.name,
                taskname="庆余年",
                media_type="tv",
                strm_root_dirs=[],
            )
            assert ("se", "1", "1", "", "") in existing_keys
            assert ("se", "1", "3", "", "") in existing_keys
            assert ("se", "1", "2", "", "") not in existing_keys
            assert ("se", "1", "5", "", "") not in existing_keys

            # acc2 未配置自定义冗余路径，其 /自定义隔离/旧版 下 S01E04 正常识别
            detailed_acc2 = library_episode_dedup.collect_library_existing_episodes_detailed(
                db,
                account_name=acc2.name,
                taskname="庆余年",
                media_type="tv",
            )
            assert "S01E04" in detailed_acc2

            # backup_restore 声明式导出与导入往返 + 非法路径拦截
            exported = backup_restore.export_declarative_config(db)
            sc_map = exported.get("system_configs") or {}
            assert redundant_service.REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY in sc_map
            raw_exported_val = sc_map[redundant_service.REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY]
            exported_obj = json.loads(raw_exported_val) if isinstance(raw_exported_val, str) else raw_exported_val
            assert exported_obj == {
                "custom_enabled": True,
                "accounts": {str(acc1.id): "/自定义隔离/旧版"},
            }

            # 导入非法路径应被强校验拒绝
            bad_cfg = {
                "system_configs": {
                    redundant_service.REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY: {
                        "custom_enabled": True,
                        "accounts": {str(acc1.id): "/待整理/子目录"},
                    }
                }
            }
            with pytest.raises(ValueError, match="不得与源扫描目录"):
                backup_restore.import_declarative_config(db, bad_cfg, dry_run=False)

            # 导入合法新路径往返生效
            good_cfg = {
                "system_configs": {
                    redundant_service.REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY: {
                        "custom_enabled": True,
                        "accounts": {str(acc1.id): "/备份恢复隔离区/冗余"},
                    }
                }
            }
            imp_res = backup_restore.import_declarative_config(db, good_cfg, dry_run=False)
            db.commit()
            assert imp_res["diff"]["system_configs"]["update"] == 1
            assert (
                redundant_service.get_effective_custom_redundant_root_for_account(db, acc1.id)
                == "/备份恢复隔离区/冗余"
            )
    finally:
        eng.dispose()


def test_operation_logs_module_labels_and_dynamic_dropdown(tmp_path: Path) -> None:
    eng, Sess = _make_isolated_db(tmp_path, "op_logs.db")
    try:
        with Sess() as db:
            user = _grant_user_perms(db, username="ops_reader", perms=[TASK_READ])
            db.add(
                OperationLog(
                    module="drama_quality_policy",
                    action="upgrade",
                    status="success",
                    trigger="auto",
                    summary="自动洗版完成",
                )
            )
            db.add(
                OperationLog(
                    module="custom_future_module",
                    action="run",
                    status="success",
                    trigger="manual",
                    summary="动态新增模块日志",
                )
            )
            db.commit()
            uid = int(user.id)

            # 静态注册表覆盖近期核心新增模块中文标签
            for mod in ("drama_quality_policy", "drive_trash", "monitor_organize", "strm_scrape", "edge_gateway"):
                assert mod in operation_logs.OPERATION_MODULE_LABELS
                assert operation_logs.OPERATION_MODULE_LABELS[mod] != mod

            # 动态枚举同时包含静态模块与 DB 中新出现的未知模块
            opts = operation_logs.list_operation_modules(db)
            opt_map = {o["code"]: o["label"] for o in opts}
            assert opt_map["drama_quality_policy"] == "画质与洗版策略"
            assert opt_map["edge_gateway"] == "外部边缘网关"
            assert opt_map["custom_future_module"] == "custom_future_module"

        def _override_get_db():
            with Sess() as s:
                yield s

        app.dependency_overrides[get_db] = _override_get_db
        try:
            client = TestClient(app)
            hdr = _make_auth_header(uid, [TASK_READ])
            r = client.get("/api/operation-logs", headers=hdr)
            assert r.status_code == 200
            body = r.json()
            assert "drama_quality_policy" in body["modules"]
            assert "custom_future_module" in body["modules"]
            assert any(
                o["code"] == "drama_quality_policy" and o["label"] == "画质与洗版策略"
                for o in (body.get("module_options") or [])
            )
            assert any(o["code"] == "custom_future_module" for o in (body.get("module_options") or []))
            assert any(
                it["module"] == "drama_quality_policy" and it["module_label"] == "画质与洗版策略"
                for it in body["items"]
            )
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        eng.dispose()


def test_stage1_r_fail_closed_case_slash_strict_bool_and_tg_daemon_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：S1-260-F1（冲突 Fail-Closed）、S1-260-F2（大小写+双斜杠重叠）、S1-260-F3（严格布尔）、PROD-HOTFIX-TG（SQLite 锁不退线程）。"""
    import threading
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    from app.extensions.runtime import telegram_bot_manager as tg_mod

    # 1) S1-260-F1: applier.execute_item 在 conflict_policy in ("redundant", "upgrade") 且 redundant_root 为空时 Fail-Closed 跳过，绝不穿透落盘
    move_called: list[Any] = []
    rename_called: list[Any] = []

    class _ConflictAdapter:
        DRIVE_TYPE = "quark"
        supports_move = True

        def get_fids(self, paths):
            return [{"file_path": paths[0], "fid": "dir_target"}]

        def ls_dir(self, fid, **kwargs):
            return {"code": 0, "data": {"list": [{"fid": "old_fid", "file_name": "Show.S01E01.mkv", "dir": False, "size": 1000}]}}

        def rename(self, fid, new_name):
            rename_called.append((fid, new_name))
            return {"code": 0, "data": {"fid": fid}}

        def move_files(self, fids, target_dir_fid):
            move_called.append((list(fids), target_dir_fid))
            return {"code": 0}

    ad = _ConflictAdapter()
    for pol in ("redundant", "upgrade"):
        out = applier.execute_item(
            ad,
            fid="new_fid",
            origin_name="Show.S01E01.mkv",
            target_name="Show.S01E01.mkv",
            rel_dir="",
            target_root="/影视库",
            conflict_policy=pol,
            dry_run=False,
            redundant_root=None,
            force_redundant=False,
        )
        assert out.status == "skipped"
        assert "未解析到合法冗余区目录" in out.message
    assert move_called == []
    assert rename_called == []

    # 2) S1-260-F2: validate_redundant_root 折叠源/目标双斜杠且云盘路径大小写不敏感重叠拦截
    for bad_red, src, tgt in [
        ("/media/tv", "//Media//TV", ""),
        ("/media/tv/sub", "/MEDIA/TV/", ""),
        ("/media", "/Media/TV", ""),
        ("/archive/old", "", "//ARCHIVE//OLD//"),
        ("/ARCHIVE", "", "/archive/old/sub"),
    ]:
        with pytest.raises(ValueError, match="不得与"):
            applier.validate_redundant_root(bad_red, source_root=src, target_root=tgt, local=False)

    # 3) S1-260-F3: backup_restore 与 validate_account_redundant_settings 严格要求 custom_enabled 为 bool
    eng, Sess = _make_isolated_db(tmp_path, "s1r_bool.db")
    try:
        with Sess() as db:
            _u, acc1, _acc2 = _seed_user_and_accounts(db)
            db.commit()
            for invalid_flag in ("false", "true", 1, 0, None):
                with pytest.raises(ValueError, match="布尔值"):
                    redundant_service.validate_account_redundant_settings(
                        db,
                        custom_enabled=invalid_flag,
                        accounts={str(acc1.id): "/隔离区/旧版"},
                    )
                with pytest.raises(ValueError, match="布尔值"):
                    backup_restore.import_declarative_config(
                        db,
                        {
                            "system_configs": {
                                redundant_service.REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY: {
                                    "custom_enabled": invalid_flag,
                                    "accounts": {str(acc1.id): "/隔离区/旧版"},
                                }
                            }
                        },
                        dry_run=True,
                    )
    finally:
        eng.dispose()

    # 4) PROD-HOTFIX-TG: _load_runtime 首次抛 OperationalError("database is locked") 时守护线程绝不退出，退避后自动恢复轮询
    mgr = tg_mod.TelegramBotManager()
    state = {"load_calls": 0, "poll_calls": 0}
    polled_event = threading.Event()

    class _FakeClient:
        def get_updates(self, *, offset: int, timeout: int = 20):
            state["poll_calls"] += 1
            polled_event.set()
            mgr._stop.set()
            return []

    class _FakeHandler:
        def handle_update(self, update):
            return None

    fake_cfg = SimpleNamespace(enabled=True, proxy_source="direct", proxy_summary="直连")

    def _flaky_load_runtime():
        state["load_calls"] += 1
        if state["load_calls"] == 1:
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))
        return fake_cfg, _FakeClient(), _FakeHandler()

    monkeypatch.setattr(mgr, "_load_runtime", _flaky_load_runtime)
    monkeypatch.setattr(mgr, "_record_bot_log", lambda **kw: None)
    monkeypatch.setattr(tg_mod, "_run_db_op_with_retry", lambda fn, **kw: 0)
    # 加速退避等待，确保单元测试毫秒级验证恢复循环
    monkeypatch.setattr(mgr._wakeup, "wait", lambda timeout=None: False)

    t = threading.Thread(target=mgr._run, daemon=True)
    t.start()
    assert polled_event.wait(timeout=5.0), "TG Bot 守护线程在首次 database is locked 后未自动恢复轮询"
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert state["load_calls"] >= 2
    assert state["poll_calls"] == 1

