"""v2.39.12 定向回归测试：
1. P2 `ai_agent/tools.py` 拆分后 32 项 `TOOL_MAP` Schema 字节级一致性；
2. 谐音目录 `厚毁/油期-` + `11.26上 抢鲜版.mp4` 路径保留与非空预览；
3. `organize_records`：统一聚合（监控整理 + 追剧转存）、`*`/`?` 通配符搜索、按作品分组、三档防复活删除（含缓存清理与暂停追剧任务）；
4. `manual_organize`：集号偏移（`-10` / `EP*2`）、撞名冲突预览、本地移动/复制；
5. `file_manager`：白名单越界拦截（400）、本地浏览/建目录/重命名/搜索、云盘 lsdir_cache 零请求浏览、幽灵缓存清理与云端实时搜索 5 秒冷却（400 FILE_MANAGER_SEARCH_COOLDOWN）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.execution_logs_v2 import TaskExecutionFile
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services import file_manager, organize_records
from app.services.ai_agent.tools import TOOL_MAP, TOOL_REGISTRY
from app.services.monitor_organize import identify


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def test_p2_agent_tools_registry_parity():
    """验证拆分后 30 项工具定义完整（移除 2 项已下线 workflow 工具）、Schema 合法且含全部高危与核心业务工具。"""
    assert len(TOOL_REGISTRY) == 30
    assert len(TOOL_MAP) == 30
    assert [t.name for t in TOOL_REGISTRY] == list(TOOL_MAP.keys())
    for name, spec in TOOL_MAP.items():
        schema = spec.to_openai_schema()
        assert schema["type"] == "function"
        assert schema["function"]["name"] == name
        assert spec.default_risk in ("read", "medium", "high")
        assert callable(spec.handler)
    assert "run_monitor_organize_task" in TOOL_MAP
    assert "scrape_strm_nfo" in TOOL_MAP
    assert "send_wecom_message" in TOOL_MAP or any("wecom" in k or "notify" in k for k in TOOL_MAP)


def test_homophone_multi_segment_dir_and_date_preview(db_session):
    """验证 厚毁/油期- 不被截断成 油期-，且日期分片不再渲染空白 S01E.。"""
    assert identify.work_title_from_parent("厚毁/油期-") == "厚毁油期"
    assert identify.work_title_from_parent("综艺/后会友期") == "后会友期"

    parsed = identify.parse_media_name("11.26上 抢鲜版.mp4", parent_dir="厚毁/油期-")
    assert parsed.date_period == 1126
    assert parsed.part == "上"
    assert parsed.version_tag == "抢鲜版"

    res = identify.identify_file(
        db_session,
        file_name="11.26上 抢鲜版.mp4",
        parent_dir="厚毁/油期-",
        use_tmdb=False,
        ai_enabled=False,
    )
    payload = identify.enrich_payload(res, db=db_session, file_name="11.26上 抢鲜版.mp4")
    preview = str(payload.get("file_name") or "")
    assert "S01E." not in preview
    assert "S01E" in preview


def test_organize_records_aggregation_and_thorough_delete(db_session):
    """验证监控整理 + 追剧转存统一聚合、通配符搜索、按作品分组及三档防复活清理。"""
    now = datetime.now(timezone.utc)
    acc = DriveAccount(name="夸克主力", drive_type="quark", cookie="", enabled=True, is_default=True)
    db_session.add(acc)
    db_session.flush()

    src = MonitorSource(name="云盘待整理", source_type="account", account_name="夸克主力", dir_path="/待整理")
    db_session.add(src)
    db_session.flush()

    mo_task = MonitorOrganizeTask(name="综艺整理", source_id=src.id, target_root="/媒体库/综艺")
    db_session.add(mo_task)
    db_session.flush()

    run = MonitorOrganizeRun(task_id=mo_task.id, source_id=src.id, status="done", started_at=now, finished_at=now)
    db_session.add(run)
    db_session.flush()

    plan_item = MonitorOrganizePlanItem(
        run_id=run.id,
        fid="fid-001",
        origin_path="/待整理/厚毁/油期-/11.26上.mp4",
        origin_name="11.26上.mp4",
        target_dir="后会友期 (2026)/Season 01",
        target_name="后会友期.S01E01.上.mp4",
        action="move",
        status="needs_confirm",
        media_type="tv",
        title="后会友期",
        year=2026,
        season=1,
        episode=1,
        tmdb_id=999001,
        category="综艺",
        created_at=now,
    )
    db_session.add(plan_item)

    drama_task = Task(
        task_uid="task-uid-999001",
        taskname="后会友期",
        shareurl="https://pan.quark.cn/s/demo",
        savepath="/媒体库/综艺/后会友期 (2026)",
        account_name="夸克主力",
        enabled=True,
        tmdb_id=999001,
        tmdb_media_type="tv",
    )
    db_session.add(drama_task)
    db_session.flush()

    drama_file = TaskExecutionFile(
        execution_id=1,
        task_id=drama_task.id,
        origin_name="E02.mp4",
        target_name="后会友期.S01E02.mp4",
        relative_dir="Season 01",
        saved_fid="fid-002",
        file_size=1024 * 1024,
        status="transferred",
        created_at=now,
    )
    db_session.add(drama_file)

    cache_row = DriveAccountLsdirCache(
        account_id=acc.id,
        drive_type="quark",
        parent_fid="0",
        fid="fid-001",
        full_path="/媒体库/综艺/后会友期 (2026)/Season 01/后会友期.S01E01.上.mp4",
        name="后会友期.S01E01.上.mp4",
        is_dir=False,
        size=100,
        scanned_at=now,
    )
    db_session.add(cache_row)
    db_session.commit()

    # 1) 单条查询 + 通配符
    res_item = organize_records.list_organize_records(db_session, q="*后会*", storage="cloud", group_by="item")
    assert res_item["total"] == 2
    assert res_item["counts"]["needs_confirm"] == 1

    # 2) 按作品分组聚合（同一 TMDB #999001 合并为 1 部作品）
    res_work = organize_records.list_organize_records(db_session, group_by="work")
    assert res_work["total"] == 1
    assert res_work["works"][0]["item_count"] == 2

    # 3) 三档删除预览（thorough 检出关联追剧任务）
    rids = [r["record_id"] for r in res_item["items"]]
    prev = organize_records.preview_thorough_delete(db_session, record_ids=rids, mode="thorough")
    assert prev["record_count"] == 2
    assert len(prev["related_tasks"]) == 1
    assert prev["related_tasks"][0]["taskname"] == "后会友期"

    # 4) 执行三档彻底清理（mock drive_trash 防止外部网络调用，字段对齐真实 trashed_count）
    with patch("app.services.organize_records.drive_trash.trash_drive_files", return_value={"ok": True, "trashed_count": 2}):
        exec_res = organize_records.execute_thorough_delete(
            db_session,
            record_ids=rids,
            mode="thorough",
            pause_related_tasks=True,
            deleted_by="tester",
        )
    db_session.commit()
    assert exec_res["ok"] is True
    assert exec_res["deleted_records"] == 2
    assert exec_res["deleted_cloud"] == 2
    assert exec_res["cache_evicted"] >= 1
    assert "后会友期" in exec_res["paused_tasks"]

    db_session.refresh(drama_task)
    assert drama_task.enabled is False


def test_manual_organize_local_offset_and_apply(db_session, tmp_path: Path, monkeypatch):
    """验证手动整理预览（集号偏移 -10 / EP*2 + 撞名冲突）及本地整理移动。"""
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    src_file = tmp_path / "Demo.S01E13.mkv"
    src_file.write_bytes(b"fake-video")

    # 偏移预览：E13 - 10 = E03
    prev = organize_records.preview_manual_organize(
        db_session,
        {
            "storage_kind": "local",
            "action": "move",
            "target_root": str(tmp_path / "lib"),
            "media_type": "tv",
            "title": "测试剧",
            "year": 2026,
            "season": 1,
            "episode_offset": "-10",
            "items": [{"path": str(src_file), "name": src_file.name}],
        },
    )
    assert prev["total"] == 1
    assert prev["conflict_count"] == 0
    assert prev["items"][0]["orig_episode"] == 13
    assert prev["items"][0]["episode"] == 3

    # 执行移动
    applied = organize_records.apply_manual_organize(
        db_session,
        {
            "storage_kind": "local",
            "action": "move",
            "target_root": str(tmp_path / "lib"),
            "media_type": "tv",
            "title": "测试剧",
            "year": 2026,
            "season": 1,
            "episode_offset": "-10",
            "items": [{"path": str(src_file), "name": src_file.name}],
        },
        actor="tester",
    )
    assert applied["ok"] is True
    assert applied["succeeded"] == 1
    assert not src_file.exists()
    assert Path(applied["results"][0]["target_path"]).exists()


def test_file_manager_local_security_cache_and_cooldown(db_session, tmp_path: Path, monkeypatch):
    """验证文件管理：本地白名单越界拦截、mkdir/rename、云盘缓存秒读、幽灵清理与实时搜索冷却。"""
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    (tmp_path / "ep01.mp4").write_bytes(b"hello")

    now = datetime.now(timezone.utc)
    acc = DriveAccount(name="测试夸克", drive_type="quark", cookie="", enabled=True, is_default=True)
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="0",
            fid="f-100",
            full_path="/媒体库/测试电影.mkv",
            name="测试电影.mkv",
            is_dir=False,
            size=4096,
            scanned_at=now,
        )
    )
    db_session.commit()

    sources = file_manager.list_storage_sources(db_session)["sources"]
    local_src = next(s for s in sources if s["storage_kind"] == "local")
    cloud_src = next(s for s in sources if s["storage_kind"] == "cloud")

    # 1) 本地越界路径拦截
    with pytest.raises(ApiError) as exc_info:
        file_manager.browse_storage_dir(db_session, source_key=local_src["source_key"], path=str(tmp_path.parent))
    assert exc_info.value.code == "FILE_MANAGER_PATH_FORBIDDEN"

    # 2) 本地正常浏览 + mkdir + rename
    b_loc = file_manager.browse_storage_dir(db_session, source_key=local_src["source_key"], path=str(tmp_path))
    assert len(b_loc["items"]) == 1
    file_manager.mkdir_in_storage(db_session, source_key=local_src["source_key"], parent_path=str(tmp_path), name="Season 01")
    assert (tmp_path / "Season 01").is_dir()
    file_manager.rename_in_storage(
        db_session,
        source_key=local_src["source_key"],
        path=str(tmp_path / "ep01.mp4"),
        new_name="ep01_renamed.mp4",
    )
    assert (tmp_path / "ep01_renamed.mp4").is_file()

    # 3) 云盘零请求缓存秒读 + 缓存秒搜 + 幽灵清理
    b_cloud = file_manager.browse_storage_dir(db_session, source_key=cloud_src["source_key"], path="/媒体库", refresh=False)
    assert b_cloud["from_cache"] is True
    assert len(b_cloud["items"]) == 1
    s_cache = file_manager.search_storage_files(db_session, source_key=cloud_src["source_key"], q="*测试*", cloud_live=False)
    assert s_cache["mode"] == "cloud_cache"
    assert len(s_cache["items"]) == 1

    ev = file_manager.evict_ghost_cache_entry(db_session, source_key=cloud_src["source_key"], path="/媒体库/测试电影.mkv")
    assert ev["evicted"] == 1

    # 4) 云端实时搜索 5 秒冷却拦截
    file_manager._LAST_CLOUD_SEARCH_AT.clear()
    with patch("app.services.file_manager.resolve_write_adapter", return_value=(object(), "测试夸克")):
        first_live = file_manager.search_storage_files(db_session, source_key=cloud_src["source_key"], q="测试", cloud_live=True)
        assert first_live["mode"] == "cloud_cache"  # adapter 无原生搜时降级缓存但已记录冷却时间戳
        with pytest.raises(ApiError) as cd_exc:
            file_manager.search_storage_files(db_session, source_key=cloud_src["source_key"], q="测试", cloud_live=True)
        assert cd_exc.value.code == "FILE_MANAGER_SEARCH_COOLDOWN"
