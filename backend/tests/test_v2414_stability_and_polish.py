"""v2.41.4 回归测试：detail_json 防截断、139 秒传顺序、Season 00 反查、预览覆写、通知全链路与日报、P0 止血项与适配器补丁。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.aliyun_adapter import AliyunAdapter
from app.extensions.adapters.baidu_adapter import BaiduAdapter
from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
from app.models.operation_log import OperationLog
from app.models.system_config import SystemConfig
from app.models.task import Task
from app.schemas.task_browse import SharePreviewIn
from app.services import operation_logs
from app.services.manual_organize_ops import _expand_cloud_dir_live
from app.services.monitor_organize import applier, identify, scanner
from app.services.notifications.daily_digest import build_daily_subscription_digest
from app.services.notifications.sender import NOTIFY_TEMPLATES_KEY, load_notify_templates
from app.services.task_share_preview import _resolve_tmdb_preview_meta


@pytest.fixture()
def db_session(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'v2414.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sess = Session()
    try:
        yield sess
    finally:
        sess.close()
        engine.dispose()


def test_safe_json_never_truncates_mid_json_and_handles_corrupted_rows():
    big_items = [
        {"index": i, "src_path": f"/影视/电视剧/测试作品_{i}/Season 01/第{i:03d}集_超长中文文件名描述_2160p_HEVC.mkv", "action": "same"}
        for i in range(800)
    ]
    serialized = operation_logs._safe_json({"root": "/影视", "summary": {"total": 800}, "items": big_items})
    assert serialized is not None
    assert len(serialized.encode("utf-8")) <= 60000
    parsed = json.loads(serialized)
    assert parsed["root"] == "/影视"
    assert parsed["_truncated"] is True
    assert parsed["_items_total"] == 800
    assert isinstance(parsed["items"], list)

    corrupted = operation_logs.safe_load_detail_json('{"root":"/影视","items":[{"src_path":"/a')
    assert corrupted["_corrupted"] is True
    assert operation_logs.safe_load_detail_json('{"ok": true}') == {"ok": True}


def test_cloud139_save_file_snapshots_before_posting():
    call_order: list[str] = []
    adapter = Cloud139Adapter.__new__(Cloud139Adapter)
    adapter._phone = "13800138000"

    def fake_snapshot(cid: str, max_items: int = 1000):
        call_order.append("snapshot")
        return {"old_fid": "old.mp4"}

    def fake_post(path: str, body: dict):
        call_order.append("post")
        return {"taskID": "t-123"}

    def fake_align(cid, names, before_items=None, **kwargs):
        call_order.append("align")
        assert before_items == {"old_fid": "old.mp4"}
        return ["new_fid_1"]

    adapter.snapshot_dest_dir_items = fake_snapshot
    adapter._share_kd_post = fake_post
    adapter.align_saved_fids_from_dir = fake_align

    res = adapter.save_file(
        fid_list=["/share/ep13.iso"],
        fid_token_list=[json.dumps({"path": "/share/ep13.iso", "dir": 0})],
        to_pdir_fid="/target",
        pwd_id="link1",
        stoken=json.dumps({"passwd": ""}),
        file_names=["13-老猫.iso"],
    )
    assert res["code"] == 0
    assert res["data"]["save_as_top_fids"] == ["new_fid_1"]
    assert call_order == ["snapshot", "post", "align"]


def test_match_tmdb_special_episode_three_tiers():
    seasons_full = [
        {
            "season_number": 0,
            "episodes": [
                {"episode_number": 1, "name": "先导片：启程出发", "air_date": "2026-10-01"},
                {"episode_number": 2, "name": "幕后花絮特别企划", "air_date": "2026-10-08"},
                {"episode_number": 131, "name": "完全不相关的超长海外特辑回顾节目名称", "air_date": "2025-01-01"},
            ],
        }
    ]
    # Tier 1: exact air_date
    m1 = identify.match_tmdb_special_episode(
        seasons_full, file_name="2026-10-01 先导片.mp4", show_title="现在就出发", air_date=date(2026, 10, 1)
    )
    assert m1 is not None and m1["episode"] == 1 and m1["match_source"] == "tmdb_s00_air_date"

    # Tier 2: high similarity subtitle
    m2 = identify.match_tmdb_special_episode(
        seasons_full, file_name="现在就出发 幕后花絮特别企划 2160p.mp4", show_title="现在就出发"
    )
    assert m2 is not None and m2["episode"] == 2 and m2["match_source"].startswith("tmdb_s00_title")

    # Tier 3: unlisted extra does NOT falsely match S00E131, falls back safely to max+1 (132)
    m3 = identify.match_tmdb_special_episode(
        seasons_full, file_name="现在就出发 超前彩蛋未播片段.mp4", show_title="现在就出发"
    )
    assert m3 is not None and m3["episode"] == 132 and m3["match_source"] == "tmdb_s00_safe_fallback"


def test_share_preview_respects_per_task_variety_overrides(db_session):
    payload = SharePreviewIn(
        shareurl="https://pan.quark.cn/s/abcdef123456",
        variety_episode_mode="slot",
        variety_extra_policy="season00",
    )
    meta = _resolve_tmdb_preview_meta(db_session, payload)
    assert meta.variety_episode_mode == "slot"
    assert meta.variety_extra_policy == "season00"


def test_notify_templates_smooth_upgrade_legacy_defaults_and_preserve_custom(db_session):
    legacy = {
        "quiet_hours_enabled": True,
        "quiet_start": "23:00",
        "quiet_end": "07:00",
        "aggregate_window_s": 0,
        "events": {
            "drama_saved": {"enabled": False, "label": "追剧转存完成", "title": "🎬 追剧更新通知", "body": "{task_name} 新增转存 {count} 个文件"},
            "organize_done": {"enabled": True, "label": "监控整理入库", "title": "📦 媒体整理完成", "body": "{task_name} 成功 {applied} / 跳过 {skipped} / 冗余 {redundant}"},
            "task_done": {"enabled": True, "label": "自定义", "title": "我的自定义标题", "body": "我的自定义正文 {task_name}"},
        },
    }
    db_session.add(SystemConfig(config_key=NOTIFY_TEMPLATES_KEY, config_json=json.dumps(legacy, ensure_ascii=False)))
    db_session.commit()

    loaded = load_notify_templates(db_session)
    # 旧默认精简串自动平滑升级到富文本（且保留用户 enabled=False 开关）
    assert loaded["events"]["drama_saved"]["enabled"] is False
    assert "{title_year}" in loaded["events"]["drama_saved"]["title"]
    assert "{works_summary}" in loaded["events"]["organize_done"]["body"]
    # 用户主动修改过的自定义模板原样保留
    assert loaded["events"]["task_done"]["title"] == "我的自定义标题"
    assert loaded["daily_digest_enabled"] is True


def test_daily_subscription_digest_builds_summary(db_session):
    t = Task(
        task_uid="uid-digest-1",
        task_type="drama",
        taskname="后会友期",
        shareurl="https://pan.quark.cn/s/demo",
        savepath="/转存目录/综艺/后会友期",
        account_name="夸克",
        enabled=True,
    )
    db_session.add(t)
    db_session.commit()

    title, body, stats = build_daily_subscription_digest(db_session)
    assert "每日订阅与入库日报" in title
    assert "《后会友期》" in body
    assert stats["added_today"] == 1
    assert stats["enabled_tasks"] == 1


def test_applier_replace_does_not_delete_when_supports_move_false_and_rollbacks_rename():
    deleted_calls: list[list[str]] = []

    class NoMoveAdapter:
        supports_move = False

        def ls_dir(self, fid, max_items=0):
            return {"code": 0, "data": {"list": [{"fid": "old_1", "file_name": "Show.S01E01.mkv", "dir": False}]}}

        def mkdir(self, pdir_fid, name):
            return {"code": 0, "data": {"fid": "dir_1"}}

        def delete(self, fids):
            deleted_calls.append(list(fids))
            return {"code": 0}

    out = applier.execute_item(
        NoMoveAdapter(),
        fid="src_1",
        origin_name="ep01.mkv",
        target_root="/",
        rel_dir="",
        target_name="Show.S01E01.mkv",
        conflict_policy="replace",
        dry_run=False,
        dir_cache={"/": "0"},
    )
    assert out.status == "unsupported"
    assert deleted_calls == []

    # _delete_fids checks code != 0
    bad_del = SimpleNamespace(delete=lambda fids: {"code": 1, "message": "denied"})
    assert applier._delete_fids(bad_del, ["x"]) is False

    # rename rollback when move_files fails
    rename_history: list[tuple[str, str]] = []

    class MoveFailAdapter:
        supports_move = True

        def ls_dir(self, fid, max_items=0):
            return {"code": 0, "data": {"list": []}}

        def rename(self, fid, name):
            rename_history.append((fid, name))
            return {"code": 0, "data": {"fid": fid}}

        def move_files(self, fids, to_pdir_fid):
            return {"code": 500, "message": "upstream err"}

    out2 = applier.execute_item(
        MoveFailAdapter(),
        fid="src_2",
        origin_name="raw01.mkv",
        target_root="/",
        rel_dir="",
        target_name="Show.S01E01.mkv",
        conflict_policy="skip",
        dry_run=False,
        dir_cache={"/": "0"},
        retries=1,
    )
    assert out2.status == "failed"
    assert rename_history == [("src_2", "Show.S01E01.mkv"), ("src_2", "raw01.mkv")]


def test_expand_cloud_dir_live_unwraps_adapter_dict():
    class DictLsAdapter:
        def ls_dir(self, fid, max_items=500):
            if fid == "root_fid":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "sub_fid", "file_name": "Season 01", "dir": True},
                            {"fid": "f1", "file_name": "ep01.mp4", "dir": False, "size": 1024},
                        ]
                    },
                }
            return {
                "code": 0,
                "data": {"list": [{"fid": "f2", "file_name": "ep02.mkv", "dir": False, "size": 2048}]},
            }

    found = _expand_cloud_dir_live(DictLsAdapter(), "/待整理/测试", dir_fid="root_fid")
    assert [x["name"] for x in found] == ["ep01.mp4", "ep02.mkv"]
    assert [x["fid"] for x in found] == ["f1", "f2"]


def test_local_scanner_protects_bdmv_and_adapter_patches(tmp_path: Path):
    # BDMV disc protection in walk_local_videos
    disc_dir = tmp_path / "Avatar_BD" / "BDMV" / "STREAM"
    disc_dir.mkdir(parents=True)
    (disc_dir / "00001.m2ts").write_bytes(b"0" * 16)
    normal = tmp_path / "Normal.Movie.2026.mkv"
    normal.write_bytes(b"0" * 16)
    files, _dirs, _errs = scanner.walk_local_videos(str(tmp_path))
    assert [f.name for f in files] == ["Normal.Movie.2026.mkv"]

    # Baidu ls_dir pagination
    b = BaiduAdapter.__new__(BaiduAdapter)
    b._session = object()
    b._resolve_fid_to_path = lambda p: "/movies"
    pages_called: list[int] = []

    def fake_api_list(remotepath: str, *, page: int = 1, num: int = 1000):
        pages_called.append(page)
        if page == 1:
            return {"errno": 0, "list": [{"fs_id": i, "path": f"/movies/f{i}.mp4", "isdir": 0, "size": 10} for i in range(num)]}
        return {"errno": 0, "list": [{"fs_id": num + 1, "path": f"/movies/f{num + 1}.mp4", "isdir": 0, "size": 10}]}

    b._api_list = fake_api_list
    res_b = b.ls_dir("/movies")
    assert res_b["code"] == 0
    assert len(res_b["data"]["list"]) == 1001
    assert pages_called == [1, 2]

    # Aliyun delete checks batch responses
    al = AliyunAdapter.__new__(AliyunAdapter)
    al._ensure_token_valid = lambda: True
    al._token = SimpleNamespace(default_drive_id="drv1")
    al._request = lambda *a, **kw: {"responses": [{"id": "f1", "status": 403, "body": {"code": "Forbidden", "message": "denied"}}]}
    al._check_response = lambda r: r
    al._get_error_message = lambda c: str(c)
    res_al = al.delete(["f1"])
    assert res_al["code"] == 1
    assert "denied" in res_al["message"]

    # AdapterFactory targeted clear_cache
    AdapterFactory.clear_cache()
    with AdapterFactory._cache_lock:
        AdapterFactory._instance_cache["quark:acc1:login:aaa"] = object()
        AdapterFactory._instance_cache["cloud139:acc2:login:bbb"] = object()
    removed = AdapterFactory.clear_cache(drive_type="quark", account_name="acc1")
    assert removed == 1
    assert "cloud139:acc2:login:bbb" in AdapterFactory._instance_cache
    AdapterFactory.clear_cache()
