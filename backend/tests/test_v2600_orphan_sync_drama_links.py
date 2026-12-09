"""v2.60.0 发布前热修回归测试：SyncTaskDramaLink 双向防孤儿 INNER JOIN、历史孤儿自愈与伪造 UID 仍严格 400。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.errors import ApiError
from app.core.permissions import SYNC_READ, SYNC_WRITE, TASK_READ, TASK_WRITE
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.permission import Permission
from app.models.role import Role
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.models.user import User
from app.services import sync_tasks as sync_task_service
from app.services import task_drama_ops
from app.services import tasks as task_service
from app.services.telegram_bot import actions as tg_actions


def _make_isolated_db(tmp_path: Path, name: str = "orphan_links.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


def _seed_admin_token(SessionCls) -> str:
    with SessionCls() as db:
        role = Role(name="orphan_admin", description="admin")
        db.add(role)
        db.flush()
        perms = [TASK_READ, TASK_WRITE, SYNC_READ, SYNC_WRITE]
        for code in perms:
            p = db.query(Permission).filter(Permission.code == code).first()
            if p is None:
                p = Permission(code=code, name=code)
                db.add(p)
                db.flush()
            role.permissions.append(p)
        u = User(username="orphan_adm", email="orphan_adm@local.test", hashed_password="x", is_active=True)
        u.roles.append(role)
        db.add(u)
        db.commit()
        db.refresh(u)
        return create_access_token(subject=str(u.id), permissions=perms)


def test_drama_sync_link_orphan_read_filter_self_heal_and_forged_400(tmp_path: Path) -> None:
    """删除同步任务后追剧读端不吐孤儿、历史孤儿编辑保存自清、伪造新 sync_task_uid 仍严格 400。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "drama_orphan.db")
    try:
        with SessionCls() as db:
            # 创建 1 个追剧任务 + 2 个同步任务
            drama = Task(
                task_uid="drama_u1",
                task_type="drama",
                taskname="庆余年",
                shareurl="https://115.com/s/test1",
                savepath="/剧集/庆余年",
                enabled=True,
            )
            sync_alive = SyncTask(
                uid="sync_alive_1",
                name="存活同步",
                enabled=True,
                source_type="local",
                source_path="/src1",
                target_type="local",
                target_path="/dst1",
                mode="one_way",
            )
            sync_gone = SyncTask(
                uid="sync_gone_2",
                name="待删同步",
                enabled=True,
                source_type="local",
                source_path="/src2",
                target_type="local",
                target_path="/dst2",
                mode="one_way",
            )
            db.add_all([drama, sync_alive, sync_gone])
            db.flush()
            db.add_all([
                SyncTaskDramaLink(sync_task_uid="sync_alive_1", task_uid="drama_u1", sort_order=0),
                SyncTaskDramaLink(sync_task_uid="sync_gone_2", task_uid="drama_u1", sort_order=1),
                # 历史遗留孤儿行（SyncTask 已不存在）
                SyncTaskDramaLink(sync_task_uid="sync_legacy_orphan", task_uid="drama_u1", sort_order=2),
            ])
            db.commit()

            # 1) 正常删除 sync_gone_2 后，读端仅返回存活同步任务（自动 INNER JOIN 过滤历史孤儿）
            sync_task_service.delete_sync_task(db, int(sync_gone.id))
            db.commit()

            uid_map = task_drama_ops.load_sync_task_uids_map(db, [drama])
            assert uid_map["drama_u1"] == ["sync_alive_1"]

            single_out = task_drama_ops.task_out(db, drama)
            assert single_out.sync_task_uids == ["sync_alive_1"]

            tg_dict = tg_actions._task_to_dict(db, drama)
            assert tg_dict["sync_task_uids"] == ["sync_alive_1"]
            assert tg_dict["sync_task_names"] == ["存活同步"]

            # 2) 编辑追剧任务传入历史孤儿 sync_legacy_orphan：放行并自动从表内剔除，保留 sync_alive_1
            task_service.update_task(
                db,
                int(drama.id),
                taskname="庆余年S2",
                sync_task_uids=["sync_alive_1", "sync_legacy_orphan"],
            )
            db.commit()

            raw_links = db.execute(
                select(SyncTaskDramaLink.sync_task_uid).where(SyncTaskDramaLink.task_uid == "drama_u1")
            ).scalars().all()
            assert list(raw_links) == ["sync_alive_1"]

            # 3) 新传入不存在的伪造 sync_task_uid：仍严格 400 TASK_SYNC_TASK_NOT_FOUND
            with pytest.raises(ApiError) as exc_info:
                task_service.update_task(
                    db,
                    int(drama.id),
                    sync_task_uids=["sync_alive_1", "forged_sync_uid_999"],
                )
            assert exc_info.value.http_status == 400
            assert exc_info.value.code == "TASK_SYNC_TASK_NOT_FOUND"
    finally:
        engine.dispose()


def test_sync_task_drama_link_orphan_symmetric_filter_self_heal_and_forged_400(tmp_path: Path) -> None:
    """对称场景：删除追剧任务残留孤儿链接时，同步任务路由/TG 读端过滤孤儿、编辑自清、伪造新 drama_task_uid 仍 400。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "sync_orphan.db")
    try:
        token = _seed_admin_token(SessionCls)
        with SessionCls() as db:
            drama_alive = Task(
                task_uid="drama_alive_1",
                task_type="drama",
                taskname="三体",
                shareurl="https://115.com/s/test2",
                savepath="/剧集/三体",
                enabled=True,
            )
            sync_t = SyncTask(
                uid="sync_u1",
                name="115同步到189",
                enabled=True,
                source_type="local",
                source_path="/src",
                target_type="local",
                target_path="/dst",
                mode="one_way",
            )
            db.add_all([drama_alive, sync_t])
            db.flush()
            db.add_all([
                SyncTaskDramaLink(sync_task_uid="sync_u1", task_uid="drama_alive_1", sort_order=0),
                # 历史遗留孤儿追剧链接（Task 已不存在）
                SyncTaskDramaLink(sync_task_uid="sync_u1", task_uid="drama_legacy_orphan", sort_order=1),
            ])
            db.commit()
            sync_id = int(sync_t.id)

            # TG _sync_task_to_dict 过滤孤儿追剧 UID
            tg_sync = tg_actions._sync_task_to_dict(db, sync_t)
            assert tg_sync["drama_task_uids"] == ["drama_alive_1"]
            assert tg_sync["drama_task_names"] == ["三体"]

        def _override_db():
            with SessionCls() as s:
                yield s

        app.dependency_overrides[get_db] = _override_db
        try:
            tc = TestClient(app)

            # 1) GET /api/sync-tasks 过滤孤儿追剧 UID
            r_list = tc.get("/api/sync-tasks", headers={"Authorization": f"Bearer {token}"})
            assert r_list.status_code == 200
            items = r_list.json()
            assert len(items) == 1
            assert items[0]["drama_task_uids"] == ["drama_alive_1"]

            # 2) PATCH /api/sync-tasks/{id} 带历史孤儿 UID 放行并自动自清
            r_patch = tc.patch(
                f"/api/sync-tasks/{sync_id}",
                json={"name": "115同步到189-新", "drama_task_uids": ["drama_alive_1", "drama_legacy_orphan"]},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["drama_task_uids"] == ["drama_alive_1"]

            with SessionCls() as db:
                raw_links = db.execute(
                    select(SyncTaskDramaLink.task_uid).where(SyncTaskDramaLink.sync_task_uid == "sync_u1")
                ).scalars().all()
                assert list(raw_links) == ["drama_alive_1"]

            # 3) PATCH 传入不存在的伪造追剧 UID 仍严格返 400 SYNC_DRAMA_TASK_NOT_FOUND
            r_bad = tc.patch(
                f"/api/sync-tasks/{sync_id}",
                json={"drama_task_uids": ["drama_alive_1", "forged_drama_uid_999"]},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_bad.status_code == 400
            body = r_bad.json()
            assert body.get("code") == "SYNC_DRAMA_TASK_NOT_FOUND" or (
                isinstance(body.get("detail"), dict) and body["detail"].get("code") == "SYNC_DRAMA_TASK_NOT_FOUND"
            )
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        engine.dispose()
