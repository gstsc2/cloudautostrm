"""v2.59.0 Stage 1 追剧/电影画质策略核心引擎 + 等待窗口 + 预演 + 立刻转存隔离库回归测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.routes import system_settings as sys_settings_route
from app.core.errors import ApiError
from app.db.session import SessionLocal
from app.extensions.runtime.task_executor import TaskExecutor
from app.models.audit_log import AuditLog
from app.models.task import Task
from app.models.tmdb_media_cache import TMDBMediaCache
from app.models.user import User
from app.services import backup_restore, drama_quality_policy as dqp, drama_share_autoupdate, system_settings, task_drama_ops
from app.services.task_transfer_plan import plan_drama_task_transfer

CST = timezone(timedelta(hours=8))


def _cst(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, 0, tzinfo=CST).astimezone(timezone.utc)


def test_stage1_unified_quality_parser_and_autoupdate_single_source():
    assert drama_share_autoupdate.detect_resolution_rank is dqp.detect_resolution_rank

    q4k = dqp.parse_media_quality("庆余年.S02E10.2160p.HDR10+DV.mkv", file_size=2 * 1024**3)
    assert q4k.rank == 4 and q4k.label == "4K"
    assert q4k.has_hdr is True and q4k.has_dv is True and q4k.is_dv_only is False
    assert q4k.hdr_tag == "hdr_dv"
    assert q4k.is_cam_ts is False

    q_dv_only = dqp.parse_media_quality("Dune.2024.2160p.DoVi.mkv", file_size=10 * 1024**3)
    assert q_dv_only.rank == 4 and q_dv_only.has_dv is True and q_dv_only.has_hdr is False
    assert q_dv_only.is_dv_only is True

    # .ts 视频扩展名绝不能被误判为 Telesync 枪版；综艺「抢先版」亦不误判
    q_ts_ext = dqp.parse_media_quality("三体.S01E05.4K.ts")
    assert q_ts_ext.rank == 4 and q_ts_ext.is_cam_ts is False
    q_variety = dqp.parse_media_quality("后会友期.第3期.抢先版.1080p.mp4")
    assert q_variety.is_cam_ts is False

    # 真正的 HDCAM / TS / 枪版必须被识别
    for cam_name in (
        "Movie.2026.1080p.HDCAM.mp4",
        "Movie.2026.HDTS.mkv",
        "Movie.2026.TS.x264.mkv",
        "某电影.2026.高清枪版.mp4",
    ):
        qc = dqp.parse_media_quality(cam_name)
        assert qc.is_cam_ts is True, cam_name


def test_stage1_wait_window_three_time_boundaries_0900_1600_2100():
    global_cfg = dqp.default_drama_quality_policy()
    global_cfg["enabled"] = True
    global_cfg["scope"] = "all"
    policy = dqp.resolve_effective_quality_policy(
        global_cfg,
        task_or_data={"tmdb_media_type": "tv", "extra": {}},
    )
    assert policy.enabled is True
    assert policy.mode == "wait_then_upgrade"
    assert policy.wait_max_hours == 10
    assert policy.wait_cutoff_time == "19:30"

    # Case 1: 09:00 首见 1080p -> 14:00 仍挂起（deadline=19:00）-> 16:00 出 4K 立刻放行
    state1 = dqp.normalize_quality_state(None)
    dec_0900 = dqp.evaluate_episode_quality_decision(
        "Show.S01E10.1080p.mkv",
        file_size=1500 * 1024**2,
        policy=policy,
        quality_state=state1,
        now_utc=_cst(2026, 12, 8, 9, 0),
        tz=CST,
    )
    assert dec_0900.action == "wait_higher_quality"
    assert dec_0900.wait_deadline == "2026-12-08T11:00:00Z"  # 19:00 CST == 11:00 UTC
    assert "S01E10" in state1["pending_episodes"]

    dec_1400 = dqp.evaluate_episode_quality_decision(
        "Show.S01E10.1080p.mkv",
        file_size=1500 * 1024**2,
        policy=policy,
        quality_state=state1,
        now_utc=_cst(2026, 12, 8, 14, 0),
        tz=CST,
    )
    assert dec_1400.action == "wait_higher_quality"

    dec_1600_4k = dqp.evaluate_episode_quality_decision(
        "Show.S01E10.2160p.mkv",
        file_size=3200 * 1024**2,
        policy=policy,
        quality_state=state1,
        now_utc=_cst(2026, 12, 8, 16, 0),
        tz=CST,
    )
    assert dec_1600_4k.action == "save"
    assert "S01E10" not in state1["pending_episodes"]
    assert state1["miss_high_streak"] == 0

    # Case 2: 16:00 首见 1080p -> cutoff 19:30 先到（不拖到次日 02:00），19:29 挂起，19:30 准点兜底放行
    state2 = dqp.normalize_quality_state(None)
    dec_1600 = dqp.evaluate_episode_quality_decision(
        "Show.S01E11.1080p.mkv",
        file_size=1400 * 1024**2,
        policy=policy,
        quality_state=state2,
        now_utc=_cst(2026, 12, 8, 16, 0),
        tz=CST,
    )
    assert dec_1600.action == "wait_higher_quality"
    assert dec_1600.wait_deadline == "2026-12-08T11:30:00Z"  # 19:30 CST == 11:30 UTC

    dec_1929 = dqp.evaluate_episode_quality_decision(
        "Show.S01E11.1080p.mkv",
        file_size=1400 * 1024**2,
        policy=policy,
        quality_state=state2,
        now_utc=_cst(2026, 12, 8, 19, 29),
        tz=CST,
    )
    assert dec_1929.action == "wait_higher_quality"

    dec_1930 = dqp.evaluate_episode_quality_decision(
        "Show.S01E11.1080p.mkv",
        file_size=1400 * 1024**2,
        policy=policy,
        quality_state=state2,
        now_utc=_cst(2026, 12, 8, 19, 30),
        tz=CST,
    )
    assert dec_1930.action == "save_wait_fallback"
    assert "S01E11" not in state2["pending_episodes"]
    assert state2["miss_high_streak"] == 1

    # Case 3: 21:00 晚高峰首见 1080p（已晚于 19:30）-> 立即兜底放行，绝不拖到明天
    state3 = dqp.normalize_quality_state(None)
    dec_2100 = dqp.evaluate_episode_quality_decision(
        "Show.S01E12.1080p.mkv",
        file_size=1400 * 1024**2,
        policy=policy,
        quality_state=state3,
        now_utc=_cst(2026, 12, 8, 21, 0),
        tz=CST,
    )
    assert dec_2100.action == "save_wait_fallback"
    assert "S01E12" not in state3["pending_episodes"]


def test_stage1_scope_inheritance_and_ttl_pruning():
    cfg = dqp.default_drama_quality_policy()
    # 默认全局关闭 -> 全部走 fast
    p_off = dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}})
    assert p_off.enabled is False and p_off.mode == "fast"

    # 全局开启 + scope=tv_only -> 剧集生效、电影走 fast、动漫默认关走 fast
    cfg["enabled"] = True
    cfg["scope"] = "tv_only"
    p_tv = dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}})
    assert p_tv.enabled is True and p_tv.profile == "tv" and p_tv.mode == "wait_then_upgrade"

    p_movie = dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "movie", "extra": {}})
    assert p_movie.enabled is False and p_movie.profile == "movie" and p_movie.mode == "fast"

    p_anime_off = dqp.resolve_effective_quality_policy(
        cfg,
        task_or_data={"tmdb_media_type": "tv", "extra": {}},
        tmdb_genres=[{"id": 16, "name": "动画"}],
    )
    assert p_anime_off.enabled is False and p_anime_off.profile == "anime"

    # 开启 anime 分档后生效
    cfg["profiles"]["anime"]["enabled"] = True
    cfg["profiles"]["anime"]["mode"] = "wait_quality"
    p_anime_on = dqp.resolve_effective_quality_policy(
        cfg,
        task_or_data={"tmdb_media_type": "tv", "extra": {}},
        tmdb_genres=[{"id": 16, "name": "动画"}],
    )
    assert p_anime_on.enabled is True and p_anime_on.profile == "anime" and p_anime_on.mode == "wait_quality"

    # scope=movie_only -> 仅电影生效
    cfg["scope"] = "movie_only"
    p_mv_only = dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "movie", "extra": {}})
    p_tv_excl = dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}})
    assert p_mv_only.enabled is True and p_mv_only.mode == "upgrade"
    assert p_tv_excl.enabled is False and p_tv_excl.mode == "fast"

    # 单任务 override=custom 优先级高于全局 scope 与总开关
    cfg["enabled"] = False
    p_custom = dqp.resolve_effective_quality_policy(
        cfg,
        task_or_data={
            "tmdb_media_type": "tv",
            "extra": {
                "quality_policy": {
                    "override": "custom",
                    "mode": "wait_quality",
                    "target_quality": "4k",
                    "wait_max_hours": 4,
                    "wait_cutoff_time": "20:00",
                    "hdr_preference": "exclude_dv_only",
                    "max_file_size_gb": 5,
                }
            },
        },
    )
    assert p_custom.enabled is True and p_custom.source == "task_custom"
    assert p_custom.wait_max_hours == 4 and p_custom.wait_cutoff_time == "20:00"
    assert p_custom.hdr_preference == "exclude_dv_only" and p_custom.max_file_size_gb == 5.0

    # TTL 自动裁剪：移除已入库 + >72h pending + >14d upgraded + upgraded 上限 100
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    dirty_state = {
        "pending_episodes": {
            "S01E01": {"first_seen_at": "2026-12-08T10:00:00Z"},  # saved -> drop
            "S01E02": {"first_seen_at": "2026-12-04T00:00:00Z"},  # >72h -> drop
            "S01E03": {"first_seen_at": "2026-12-08T11:00:00Z"},  # keep
        },
        "upgraded_episodes": {
            "S01E00": {"at": "2026-11-01T00:00:00Z", "from": "1080p", "to": "4k"},  # >14d -> drop
            **{f"S02E{i:03d}": {"at": (now - timedelta(hours=i)).isoformat().replace("+00:00", "Z")} for i in range(1, 120)},
        },
        "miss_high_streak": 2,
        "high_quality_unavailable_hint": False,
    }
    pruned = dqp.prune_quality_state(dirty_state, saved_ep_keys={"S01E01"}, now_utc=now)
    assert list(pruned["pending_episodes"].keys()) == ["S01E03"]
    assert "S01E00" not in pruned["upgraded_episodes"]
    assert len(pruned["upgraded_episodes"]) == 100


def test_stage1_settings_route_and_backup_restore_validation():
    with SessionLocal() as db:
        u = db.query(User).order_by(User.id.asc()).first()
        if u is None:
            u = User(username="p2590_admin", email="p2590@test.local", hashed_password="x", is_active=True)
            db.add(u)
            db.commit()
            db.refresh(u)
        current = SimpleNamespace(user=u)
        req = SimpleNamespace(headers={"user-agent": "pytest"}, client=SimpleNamespace(host="127.0.0.1"))

        init_cfg = sys_settings_route.get_drama_quality_policy_settings(db=db)
        assert init_cfg["enabled"] is False
        assert init_cfg["scope"] == "all"

        updated = sys_settings_route.put_drama_quality_policy_settings(
            request=req,  # type: ignore[arg-type]
            payload={
                "enabled": True,
                "scope": "tv_only",
                "defaults": {"wait_cutoff_time": "20:00", "hdr_preference": "exclude_dv_only"},
                "profiles": {"tv": {"wait_max_hours": 8}},
            },
            current=current,  # type: ignore[arg-type]
            db=db,
        )
        assert updated["enabled"] is True
        assert updated["scope"] == "tv_only"
        assert updated["defaults"]["wait_cutoff_time"] == "20:00"
        assert updated["defaults"]["hdr_preference"] == "exclude_dv_only"
        assert updated["profiles"]["tv"]["wait_max_hours"] == 8
        # 未触碰字段完整保留
        assert updated["profiles"]["tv"]["wait_cutoff_time"] == "19:30"

        # 非法边界必须拒绝 400
        with pytest.raises(ApiError):
            sys_settings_route.put_drama_quality_policy_settings(
                request=req,  # type: ignore[arg-type]
                payload={"defaults": {"wait_cutoff_time": "99:99"}},
                current=current,  # type: ignore[arg-type]
                db=db,
            )

        with pytest.raises(ApiError):
            sys_settings_route.put_drama_quality_policy_settings(
                request=req,  # type: ignore[arg-type]
                payload={"defaults": {"upgrade_min_size_ratio": -1.5}},
                current=current,  # type: ignore[arg-type]
                db=db,
            )

        # backup_restore 白名单导出 + 非法配置拦截 + 合法配置导入
        exported = backup_restore.export_declarative_config(db, include_secrets=False)
        assert "drama_quality_policy" in (exported.get("system_configs") or {})

        with pytest.raises(ValueError):
            backup_restore.import_declarative_config(
                db,
                {"system_configs": {"drama_quality_policy": {"defaults": {"wait_cutoff_time": "99:99"}}}},
                dry_run=True,
            )

        with pytest.raises(ValueError):
            backup_restore.import_declarative_config(
                db,
                {"system_configs": {"drama_quality_policy": {"defaults": {"upgrade_min_size_ratio": -0.5}}}},
                dry_run=True,
            )

        with pytest.raises(ValueError):
            backup_restore.import_declarative_config(
                db,
                {"system_configs": {"drama_quality_policy": "not-a-dict"}},
                dry_run=True,
            )

        imp = backup_restore.import_declarative_config(
            db,
            {
                "system_configs": {
                    "drama_quality_policy": {
                        "enabled": True,
                        "scope": "all",
                        "defaults": {"wait_cutoff_time": "19:30", "upgrade_min_size_ratio": 1.3},
                    }
                }
            },
            dry_run=False,
        )
        db.commit()
        assert imp["diff"]["system_configs"]["update"] >= 1
        reloaded = system_settings.get_drama_quality_policy(db)
        assert reloaded["defaults"]["upgrade_min_size_ratio"] == 1.3


class _FakeShareAdapter:
    DRIVE_TYPE = "quark"
    is_active = True
    nickname = "fake_quark"
    account_name = "fake_quark"

    def __init__(self, files: list[dict[str, Any]]):
        self._files = list(files)
        self.saved_calls: list[list[str]] = []
        self.delete_calls: list[Any] = []
        self.savepath_fid: dict[str, str] = {"/": "0", "/media/Show": "dest_dir_1"}

    def init(self) -> bool:
        return True

    def extract_url(self, url: str):
        return "pwd123", "", "root_share", None

    def get_stoken(self, pwd_id: str, passcode: str = ""):
        return {"status": 200, "code": 0, "data": {"stoken": "stk123"}}

    def get_detail(self, pwd_id: str, stoken: str, pdir_fid: str = ""):
        return {"status": 200, "code": 0, "data": {"list": list(self._files)}}

    def get_fids(self, paths: list[str]):
        return [{"file_path": paths[0], "fid": "dest_dir_1"}]

    def ls_dir(self, fid: str, max_items: int = 0):
        return {"status": 200, "code": 0, "data": {"list": []}}

    def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken):
        self.saved_calls.append(list(fid_list))
        return {
            "status": 200,
            "code": 0,
            "data": {"_sync": True, "save_as_top_fids": [f"saved_{fid}" for fid in fid_list]},
        }

    def rename(self, fid: str, new_name: str):
        return {"status": 200, "code": 0}

    def delete(self, fids):
        self.delete_calls.append(fids)
        return {"status": 200, "code": 0}


class _FakeAccountManager:
    def __init__(self, adapter: _FakeShareAdapter):
        self._adapter = adapter

    def init_for_tasks(self, _tasks):
        return None

    def get_adapter_for_task(self, _task_data, exclude=None):
        return self._adapter

    def get_default_adapter(self):
        return self._adapter


def test_stage1_plan_transfer_and_executor_wait_then_flush_pending():
    share_files = [
        {"fid": "f_1080", "share_fid_token": "tok_1080", "file_name": "TestShow.S01E10.1080p.mkv", "dir": False, "size": 1500 * 1024**2},
        {"fid": "f_cam", "share_fid_token": "tok_cam", "file_name": "TestShow.S01E11.1080p.HDCAM.mkv", "dir": False, "size": 900 * 1024**2},
        {"fid": "f_dv", "share_fid_token": "tok_dv", "file_name": "TestShow.S01E12.2160p.DoVi.mkv", "dir": False, "size": 3000 * 1024**2},
        {"fid": "f_big", "share_fid_token": "tok_big", "file_name": "TestShow.S01E13.2160p.mkv", "dir": False, "size": 20 * 1024**3},
        {"fid": "f_4k", "share_fid_token": "tok_4k", "file_name": "TestShow.S01E14.2160p.HDR10+DV.mkv", "dir": False, "size": 4 * 1024**3},
    ]

    with SessionLocal() as db:
        system_settings.update_drama_quality_policy(
            db,
            payload={
                "enabled": True,
                "scope": "all",
                "defaults": {
                    "mode": "wait_then_upgrade",
                    "target_quality": "4k",
                    "wait_max_hours": 10,
                    "wait_cutoff_time": "19:30",
                    "hdr_preference": "exclude_dv_only",
                    "block_cam_ts": True,
                    "max_file_size_gb": {"tv": 10.0, "movie": 0.0},
                },
                "profiles": {"tv": {"enabled": True, "mode": "wait_then_upgrade", "target_quality": "4k", "wait_max_hours": 10, "wait_cutoff_time": "19:30"}},
            },
        )
        user = db.query(User).order_by(User.id.asc()).first()
        if user is None:
            user = User(username="p2590_runner", email="runner@test.local", hashed_password="x", is_active=True)
            db.add(user)
            db.flush()

        task = Task(
            task_uid="uid_p2590_stage1_test",
            task_type="drama",
            taskname="TestShow",
            shareurl="https://pan.quark.cn/s/pwd123",
            savepath="/media/Show",
            account_name="fake_quark",
            tmdb_id=99001,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"custom_keep_me": "untouched", "dedup_library_episodes": False}, ensure_ascii=False),
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        task_id = int(task.id)

        # 1) 预演 plan_drama_task_transfer：09:00 CST
        preview_adapter = _FakeShareAdapter(share_files)
        plan_res = plan_drama_task_transfer(
            db,
            task,
            adapter_override=preview_adapter,
            dest_file_names_override=[],
            now_utc=_cst(2026, 12, 8, 9, 0),
        )
        assert plan_res["waiting_count"] == 1
        assert plan_res["wait_deadline"] == "2026-12-08T11:00:00Z"
        assert plan_res["skipped_quality_count"] == 3
        assert plan_res["transfer_count"] == 1
        assert plan_res["items_to_transfer"][0]["fid"] == "f_4k"
        assert plan_res["items_to_transfer"][0]["action"] == "save"
        actions_skipped = {it["name"]: it["action"] for it in plan_res["skipped_items"]}
        assert actions_skipped["TestShow.S01E10.1080p.mkv"] == "wait_higher_quality"
        assert actions_skipped["TestShow.S01E11.1080p.HDCAM.mkv"] == "skip_cam_blocked"
        assert actions_skipped["TestShow.S01E12.2160p.DoVi.mkv"] == "skip_dv_excluded"
        assert actions_skipped["TestShow.S01E13.2160p.mkv"] == "skip_oversize"
        assert not preview_adapter.saved_calls
        assert not preview_adapter.delete_calls

        # 2) 执行期 09:00 CST：1080p 挂起落库 quality_state，仅 4K 落盘，零删旧
        run1_adapter = _FakeShareAdapter(share_files)
        ex1 = TaskExecutor(None).run_task(
            task,
            account_manager=_FakeAccountManager(run1_adapter),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2026, 12, 8, 9, 0),
        )
        assert ex1.status == "success"
        assert run1_adapter.saved_calls == [["f_4k"]]
        assert not run1_adapter.delete_calls

        db.expire_all()
        fresh_task = db.get(Task, task_id)
        assert fresh_task is not None
        extra_after_run1 = json.loads(fresh_task.extra_json or "{}")
        assert extra_after_run1.get("custom_keep_me") == "untouched"
        pending_after_run1 = (extra_after_run1.get("quality_state") or {}).get("pending_episodes") or {}
        assert "S01E10" in pending_after_run1
        assert pending_after_run1["S01E10"]["best_seen_quality"] == "1080p"

        # 3) flush-pending 立刻转存（仅剩 1080p 挂起项）：绕过等待窗口成功落盘并清空 pending_episodes
        run2_adapter = _FakeShareAdapter([share_files[0]])
        flush_res = task_drama_ops.flush_pending_quality_wait(
            task_id=task_id,
            actor_user=user,
            client_ip="127.0.0.1",
            user_agent="pytest",
            account_manager=_FakeAccountManager(run2_adapter),
        )
        assert flush_res["ok"] is True
        assert flush_res["flushed_pending_before"] == 1
        assert flush_res["remaining_pending"] == 0
        assert run2_adapter.saved_calls == [["f_1080"]]
        assert not run2_adapter.delete_calls

        db.expire_all()
        fresh_task2 = db.get(Task, task_id)
        assert fresh_task2 is not None
        extra_after_flush = json.loads(fresh_task2.extra_json or "{}")
        assert extra_after_flush.get("custom_keep_me") == "untouched"
        assert (extra_after_flush.get("quality_state") or {}).get("pending_episodes") == {}

        audit_row = (
            db.query(AuditLog)
            .filter(AuditLog.action == "task.quality.flush_pending", AuditLog.target_id == str(task_id))
            .first()
        )
        assert audit_row is not None


def test_stage1r_s1_f4_cam_two_tier_and_movie_ep_key():
    # 正规数字/蓝光片源、中文字幕组 [TC]/[CHS&TC] 与片名开头 Cam 均不得误杀
    for legit_name in (
        "[ANi] 某动漫 - 01 [1080P][Baha][WEB-DL][AAC AVC][TC].mp4",
        "[LoliHouse] 某动漫 - 01 [1080p][CHS&TC].mkv",
        "[SubGroup] 某动漫 - 02 [1080p][TC].mp4",
        "[SubGroup] 某动漫 - 03 [1080p]【TC】.mp4",
        "Cam.2018.1080p.WEB-DL.mkv",
        "Cam.2018.1080p.mkv",
        "Movie.2026.1080p.BluRay.x264.mkv",
        "Movie.2026.1080p.MPEG-TS.mkv",
    ):
        q = dqp.parse_media_quality(legit_name)
        assert q.is_cam_ts is False, f"unexpected cam match on {legit_name}: {q.cam_matched}"

    # 真实枪版/TS/TC/HDCAM 必须稳定拦截（含无歧义词叠加 WEB-DL 与片名开头 Cam 后接 TS）
    for cam_name in (
        "Movie.2026.TS.x264.mkv",
        "Movie.2026.TC.x264.mkv",
        "Movie.2026.HDCAM.mp4",
        "Movie.2026.HDTC.mp4",
        "Movie.2026.WEB-DL.HDCAM.mp4",
        "Cam.2018.TS.x264.mkv",
        "某电影.2026.盗摄.mp4",
    ):
        q = dqp.parse_media_quality(cam_name)
        assert q.is_cam_ts is True, f"expected cam block on {cam_name}"

    # 电影 media_type='movie' 优先返回 MOVIE，禁止将 007 等片名数字误判为 S01E07
    assert dqp.derive_episode_key("007.No.Time.To.Die.2021.1080p.mkv", media_type="movie") == "MOVIE"
    assert dqp.derive_episode_key("2001.A.Space.Odyssey.2160p.mkv", media_type="movie") == "MOVIE"
    assert dqp.derive_episode_key("007.No.Time.To.Die.2021.1080p.mkv", media_type="MOVIE") == "MOVIE"


def test_stage1r_s1_f3_strict_validation_and_four_scopes():
    # 1) 四种 scope 语义校验
    cfg = dqp.default_drama_quality_policy()
    cfg["enabled"] = True
    cfg["profiles"]["tv"]["enabled"] = False
    cfg["profiles"]["movie"]["enabled"] = False
    cfg["profiles"]["anime"]["enabled"] = False
    cfg["profiles"]["variety"]["enabled"] = True

    # tv_only：排除 movie；tv 强制生效（即使 profiles.tv.enabled=False）；anime/variety 看各自开关
    cfg["scope"] = "tv_only"
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}}).enabled is True
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "movie", "extra": {}}).enabled is False
    assert dqp.resolve_effective_quality_policy(
        cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}}, tmdb_genres=[{"id": 16}]
    ).enabled is False
    assert dqp.resolve_effective_quality_policy(
        cfg, task_or_data={"tmdb_media_type": "tv", "extra": {"is_variety": True}}
    ).enabled is True

    # movie_only：仅 movie 生效（即使 profiles.movie.enabled=False），非 movie 排除
    cfg["scope"] = "movie_only"
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "movie", "extra": {}}).enabled is True
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}}).enabled is False
    assert dqp.resolve_effective_quality_policy(
        cfg, task_or_data={"tmdb_media_type": "tv", "extra": {"is_variety": True}}
    ).enabled is False

    # all：tv 与 movie 均生效（即使 profiles.*.enabled=False）；anime/variety 看各自开关
    cfg["scope"] = "all"
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}}).enabled is True
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "movie", "extra": {}}).enabled is True
    assert dqp.resolve_effective_quality_policy(
        cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}}, tmdb_genres=[{"id": 16}]
    ).enabled is False
    assert dqp.resolve_effective_quality_policy(
        cfg, task_or_data={"tmdb_media_type": "tv", "extra": {"is_variety": True}}
    ).enabled is True

    # custom：4 类分档完全独立按 profiles.<k>.enabled 控制
    cfg["scope"] = "custom"
    cfg["profiles"]["movie"]["enabled"] = True
    cfg["profiles"]["anime"]["enabled"] = True
    cfg["profiles"]["variety"]["enabled"] = False
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}}).enabled is False
    assert dqp.resolve_effective_quality_policy(cfg, task_or_data={"tmdb_media_type": "movie", "extra": {}}).enabled is True
    assert dqp.resolve_effective_quality_policy(
        cfg, task_or_data={"tmdb_media_type": "tv", "extra": {}}, tmdb_genres=[{"id": 16}]
    ).enabled is True
    assert dqp.resolve_effective_quality_policy(
        cfg, task_or_data={"tmdb_media_type": "tv", "extra": {"is_variety": True}}
    ).enabled is False

    # 2) strict=True 严格拒绝显式 null、非整型 float 与未知键，并保护已开启 enabled=True 不被重置
    with SessionLocal() as db:
        u = db.query(User).order_by(User.id.asc()).first()
        if u is None:
            u = User(username="p2590_strict", email="strict@test.local", hashed_password="x", is_active=True)
            db.add(u)
            db.commit()
            db.refresh(u)
        current = SimpleNamespace(user=u)
        req = SimpleNamespace(headers={"user-agent": "pytest"}, client=SimpleNamespace(host="127.0.0.1"))

        ok_saved = sys_settings_route.put_drama_quality_policy_settings(
            request=req,  # type: ignore[arg-type]
            payload={"enabled": True, "scope": "all"},
            current=current,  # type: ignore[arg-type]
            db=db,
        )
        assert ok_saved["enabled"] is True

        invalid_payloads = [
            {"enabled": None},
            {"scope": None},
            {"defaults": None},
            {"defaults": {"wait_max_hours": None}},
            {"defaults": {"wait_max_hours": 1.9}},
            {"defaults": {"upgrade_min_bytes_mb": {"4k_tv": 800.5}}},
            {"defaults": {"upgrade_min_bytes_mb": {"4k_unknown": 100}}},
            {"defaults": {"wait_max_hour": 8}},
            {"enbled": False},
            {"profiles": None},
            {"profiles": {"tv": None}},
            {"profiles": {"tv": {"enabled": None}}},
            {"profiles": {"tv": {"wait_max_hours": 2.5}}},
            {"profiles": {"tv": {"targe_quality": "4k"}}},
            {"profiles": {"doc": {"enabled": True}}},
        ]
        for bad in invalid_payloads:
            with pytest.raises(ApiError):
                sys_settings_route.put_drama_quality_policy_settings(
                    request=req,  # type: ignore[arg-type]
                    payload=bad,
                    current=current,  # type: ignore[arg-type]
                    db=db,
                )
            with pytest.raises(ValueError):
                backup_restore.import_declarative_config(
                    db,
                    {"system_configs": {"drama_quality_policy": bad}},
                    dry_run=True,
                )

        # 确认已开启的 enabled=True 完好无损
        after = system_settings.get_drama_quality_policy(db)
        assert after["enabled"] is True


class _MultiLinkShareAdapter(_FakeShareAdapter):
    def __init__(self, files_by_pwd: dict[str, list[dict[str, Any]]], *, subdirs_by_fid: dict[str, list[dict[str, Any]]] | None = None):
        super().__init__([])
        self._files_by_pwd = {k: list(v) for k, v in files_by_pwd.items()}
        self._subdirs_by_fid = {k: list(v) for k, v in (subdirs_by_fid or {}).items()}

    def extract_url(self, url: str):
        pwd_id = url.rstrip("/").rsplit("/", 1)[-1]
        return pwd_id, "", "root_share", None

    def get_detail(self, pwd_id: str, stoken: str, pdir_fid: str = ""):
        if pdir_fid and pdir_fid in self._subdirs_by_fid:
            return {"status": 200, "code": 0, "data": {"list": list(self._subdirs_by_fid[pdir_fid])}}
        return {"status": 200, "code": 0, "data": {"list": list(self._files_by_pwd.get(pwd_id) or [])}}

    def mkdir(self, path: str):
        return {"status": 200, "code": 0, "data": {"fid": "sub_dest_1"}}


def test_stage1r_s1_f1_same_ep_dedup_multilink_and_historical_now_utc():
    from app.services.task_share_links import new_link

    with SessionLocal() as db:
        system_settings.update_drama_quality_policy(
            db,
            payload={
                "enabled": True,
                "scope": "all",
                "defaults": {
                    "mode": "wait_then_upgrade",
                    "target_quality": "4k",
                    "wait_max_hours": 10,
                    "wait_cutoff_time": "19:30",
                    "hdr_preference": "prefer_hdr_dv",
                    "block_cam_ts": True,
                },
                "profiles": {
                    "tv": {"enabled": True, "mode": "wait_then_upgrade", "target_quality": "4k", "wait_max_hours": 10, "wait_cutoff_time": "19:30"}
                },
            },
        )
        db.commit()

        # Case 1: 同目录 720p + 1080p 命中同一集 S01E10
        dup_files = [
            {"fid": "f_720", "share_fid_token": "t_720", "file_name": "DedupShow.S01E10.720p.mkv", "dir": False, "size": 700 * 1024**2},
            {"fid": "f_1080", "share_fid_token": "t_1080", "file_name": "DedupShow.S01E10.1080p.mkv", "dir": False, "size": 1500 * 1024**2},
        ]
        task_dup = Task(
            task_uid="uid_p2590_s1r_dup",
            task_type="drama",
            taskname="DedupShow",
            shareurl="https://pan.quark.cn/s/pwd_dup",
            savepath="/media/Show",
            account_name="fake_quark",
            tmdb_id=99011,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"dedup_library_episodes": False}, ensure_ascii=False),
        )
        db.add(task_dup)
        db.commit()
        db.refresh(task_dup)

        # 09:00 预演：同集仅计 waiting_count=1（择优保留 1080p）
        plan_0900 = plan_drama_task_transfer(
            db,
            task_dup,
            adapter_override=_FakeShareAdapter(dup_files),
            dest_file_names_override=[],
            now_utc=_cst(2025, 1, 10, 9, 0),
        )
        assert plan_0900["waiting_count"] == 1
        assert plan_0900["waiting_items"][0]["fid"] == "f_1080"
        assert plan_0900["transfer_count"] == 0

        # 21:00 兜底预演 & 执行期（同时验证 S1-m1 历史 now_utc 不被墙钟误裁剪）：只存 1080p（1 个文件，不存 720p）
        plan_2100 = plan_drama_task_transfer(
            db,
            task_dup,
            adapter_override=_FakeShareAdapter(dup_files),
            dest_file_names_override=[],
            now_utc=_cst(2025, 1, 10, 21, 0),
        )
        assert plan_2100["transfer_count"] == 1
        assert plan_2100["items_to_transfer"][0]["fid"] == "f_1080"

        # 历史时间 09:00 执行：挂起 1 项且写入 DB 不被当前系统时间 (>72h) 误删（S1-m1）
        hist_adapter = _FakeShareAdapter(dup_files)
        ex_hist = TaskExecutor(None).run_task(
            task_dup,
            account_manager=_FakeAccountManager(hist_adapter),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2025, 1, 10, 9, 0),
        )
        assert ex_hist.status == "success"
        assert ex_hist.message == "已挂起 1 项等待高画质"
        assert not hist_adapter.saved_calls
        db.expire_all()
        reloaded_dup = db.get(Task, int(task_dup.id))
        assert reloaded_dup is not None
        hist_pending = (json.loads(reloaded_dup.extra_json or "{}").get("quality_state") or {}).get("pending_episodes") or {}
        assert list(hist_pending.keys()) == ["S01E10"]
        assert hist_pending["S01E10"]["best_seen_quality"] == "1080p"

        # 21:00 兜底执行：仅保存 1080p（绝不同时保存 720p）
        fallback_adapter = _FakeShareAdapter(dup_files)
        ex_fb = TaskExecutor(None).run_task(
            reloaded_dup,
            account_manager=_FakeAccountManager(fallback_adapter),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2025, 1, 10, 21, 0),
        )
        assert ex_fb.status == "success"
        assert fallback_adapter.saved_calls == [["f_1080"]]

        # Case 2: 同目录 1080p + 2160p（含 HDR 优选）：09:00 直接转存 2160p HDR，waiting_count=0
        mixed_files = [
            {"fid": "f_1080", "share_fid_token": "t_1080", "file_name": "DedupShow.S01E12.1080p.mkv", "dir": False, "size": 1500 * 1024**2},
            {"fid": "f_4k_sdr", "share_fid_token": "t_4ks", "file_name": "DedupShow.S01E12.2160p.mkv", "dir": False, "size": 4200 * 1024**2},
            {"fid": "f_4k_hdr", "share_fid_token": "t_4kh", "file_name": "DedupShow.S01E12.2160p.HDR10+DV.mkv", "dir": False, "size": 3800 * 1024**2},
        ]
        mix_adapter = _FakeShareAdapter(mixed_files)
        ex_mix = TaskExecutor(None).run_task(
            reloaded_dup,
            account_manager=_FakeAccountManager(mix_adapter),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2025, 1, 10, 9, 0),
        )
        assert ex_mix.status == "success"
        assert ex_mix.message == "执行完成"
        assert mix_adapter.saved_calls == [["f_4k_hdr"]]

        # Case 3: 多链接（Link1 1080p 挂起 -> Link2 4K 落盘；以及 Link1 4K 落盘 -> Link2 1080p 不写 pending）
        links_a = [
            new_link("https://pan.quark.cn/s/link_low"),
            new_link("https://pan.quark.cn/s/link_4k"),
        ]
        task_ml = Task(
            task_uid="uid_p2590_s1r_ml",
            task_type="drama",
            taskname="MultiLinkShow",
            shareurl="https://pan.quark.cn/s/link_low",
            shareurl_list_json=json.dumps(links_a, ensure_ascii=False),
            savepath="/media/Show",
            account_name="fake_quark",
            tmdb_id=99012,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"dedup_library_episodes": False}, ensure_ascii=False),
        )
        db.add(task_ml)
        db.commit()
        db.refresh(task_ml)

        ml_adapter = _MultiLinkShareAdapter(
            {
                "link_low": [
                    {"fid": "ml_1080", "share_fid_token": "t1", "file_name": "MultiLinkShow.S01E20.1080p.mkv", "dir": False, "size": 1200 * 1024**2},
                ],
                "link_4k": [
                    {"fid": "ml_4k", "share_fid_token": "t2", "file_name": "MultiLinkShow.S01E20.2160p.mkv", "dir": False, "size": 3600 * 1024**2},
                ],
            }
        )
        ex_ml = TaskExecutor(None).run_task(
            task_ml,
            account_manager=_FakeAccountManager(ml_adapter),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2026, 12, 8, 9, 0),
        )
        assert ex_ml.status == "success"
        assert ex_ml.message == "执行完成"
        assert ml_adapter.saved_calls == [["ml_4k"]]
        db.expire_all()
        ml_reloaded = db.get(Task, int(task_ml.id))
        assert ml_reloaded is not None
        assert (json.loads(ml_reloaded.extra_json or "{}").get("quality_state") or {}).get("pending_episodes") == {}

        # 反序多链接：Link1 4K 落盘 -> Link2 1080p 直接跳过，不重写 pending_episodes
        links_b = [
            new_link("https://pan.quark.cn/s/link_4k"),
            new_link("https://pan.quark.cn/s/link_low"),
        ]
        ml_reloaded.shareurl = "https://pan.quark.cn/s/link_4k"
        ml_reloaded.shareurl_list_json = json.dumps(links_b, ensure_ascii=False)
        db.commit()
        db.refresh(ml_reloaded)

        ml_adapter_rev = _MultiLinkShareAdapter(
            {
                "link_4k": [
                    {"fid": "ml_4k_2", "share_fid_token": "t2", "file_name": "MultiLinkShow.S01E21.2160p.mkv", "dir": False, "size": 3600 * 1024**2},
                ],
                "link_low": [
                    {"fid": "ml_1080_2", "share_fid_token": "t1", "file_name": "MultiLinkShow.S01E21.1080p.mkv", "dir": False, "size": 1200 * 1024**2},
                ],
            }
        )
        ex_ml_rev = TaskExecutor(None).run_task(
            ml_reloaded,
            account_manager=_FakeAccountManager(ml_adapter_rev),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2026, 12, 8, 9, 0),
        )
        assert ex_ml_rev.status == "success"
        assert ex_ml_rev.message == "执行完成"
        assert ml_adapter_rev.saved_calls == [["ml_4k_2"]]
        db.expire_all()
        ml_reloaded2 = db.get(Task, int(task_ml.id))
        assert ml_reloaded2 is not None
        assert (json.loads(ml_reloaded2.extra_json or "{}").get("quality_state") or {}).get("pending_episodes") == {}

        # Case 4: 子目录内 720p + 1080p 同集（_sync_share_dir）：09:00 仅挂起 1 项；21:00 兜底仅存 1080p（1 个文件）
        task_sub = Task(
            task_uid="uid_p2590_s1r_sub",
            task_type="drama",
            taskname="SubdirShow",
            shareurl="https://pan.quark.cn/s/sub_root",
            savepath="/media/SubdirShow",
            account_name="fake_quark",
            tmdb_id=99013,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"dedup_library_episodes": False}, ensure_ascii=False),
        )
        db.add(task_sub)
        db.commit()
        db.refresh(task_sub)

        sub_files = {
            "sub_root": [{"fid": "dir_s1", "file_name": "Season 1", "dir": True}],
        }
        sub_children = {
            "dir_s1": [
                {"fid": "sub_720", "share_fid_token": "ts1", "file_name": "SubdirShow.S01E15.720p.mkv", "dir": False, "size": 650 * 1024**2},
                {"fid": "sub_1080", "share_fid_token": "ts2", "file_name": "SubdirShow.S01E15.1080p.mkv", "dir": False, "size": 1450 * 1024**2},
            ]
        }
        sub_adapter_wait = _MultiLinkShareAdapter(sub_files, subdirs_by_fid=sub_children)
        ex_sub_wait = TaskExecutor(None).run_task(
            task_sub,
            account_manager=_FakeAccountManager(sub_adapter_wait),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2026, 12, 8, 9, 0),
        )
        assert ex_sub_wait.status == "success"
        assert ex_sub_wait.message == "已挂起 1 项等待高画质"
        assert not sub_adapter_wait.saved_calls

        sub_adapter_fb = _MultiLinkShareAdapter(sub_files, subdirs_by_fid=sub_children)
        ex_sub_fb = TaskExecutor(None).run_task(
            task_sub,
            account_manager=_FakeAccountManager(sub_adapter_fb),
            init_account_for_task=False,
            defer_plugins=True,
            audit_enabled=False,
            quality_now_utc=_cst(2026, 12, 8, 21, 0),
        )
        assert ex_sub_fb.status == "success"
        assert sub_adapter_fb.saved_calls == [["sub_1080"]]


def test_stage1r_s1_f2_flush_pending_fail_skip_and_linked_sync(monkeypatch: pytest.MonkeyPatch):
    from app.models.drive_account import DriveAccount
    from app.services import drama_linked_pipeline
    from app.services.background_jobs import background_job_manager

    class _FailingTokenAdapter(_FakeShareAdapter):
        def get_stoken(self, pwd_id: str, passcode: str = ""):
            return {"status": 404, "code": 404, "message": "分享链接已失效"}

    with SessionLocal() as db:
        user = db.query(User).order_by(User.id.asc()).first()
        if user is None:
            user = User(username="p2590_f2", email="f2@test.local", hashed_password="x", is_active=True)
            db.add(user)
            db.flush()

        acc = db.query(DriveAccount).filter(DriveAccount.name == "fake_quark_f2").first()
        if acc is None:
            acc = DriveAccount(name="fake_quark_f2", drive_type="quark", cookie="fake=1", enabled=True)
            db.add(acc)
            db.flush()

        t_fail = Task(
            task_uid="uid_p2590_s1r_fail",
            task_type="drama",
            taskname="FailShow",
            shareurl="https://pan.quark.cn/s/expired123",
            savepath="/media/FailShow",
            account_name="fake_quark_f2",
            tmdb_id=99021,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"dedup_library_episodes": False}, ensure_ascii=False),
        )
        t_skip = Task(
            task_uid="uid_p2590_s1r_skip",
            task_type="drama",
            taskname="SkipShow",
            shareurl="https://pan.quark.cn/s/banned123",
            shareurl_ban="分享链接已封禁",
            savepath="/media/SkipShow",
            account_name="fake_quark_f2",
            tmdb_id=99022,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"dedup_library_episodes": False}, ensure_ascii=False),
        )
        t_link = Task(
            task_uid="uid_p2590_s1r_link",
            task_type="drama",
            taskname="LinkShow",
            shareurl="https://pan.quark.cn/s/linkok123",
            savepath="/media/LinkShow",
            account_name="fake_quark_f2",
            tmdb_id=99023,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"dedup_library_episodes": False}, ensure_ascii=False),
        )
        db.add_all([t_fail, t_skip, t_link])
        db.commit()
        actor = SimpleNamespace(id=int(user.id), username=str(user.username))
        fail_id, skip_id, link_id = int(t_fail.id), int(t_skip.id), int(t_link.id)

    # 1) 失败态：禁止伪绿 ok=True，必须透出失败原因
    res_fail = task_drama_ops.flush_pending_quality_wait(
        task_id=fail_id,
        actor_user=actor,
        client_ip="127.0.0.1",
        account_manager=_FakeAccountManager(_FailingTokenAdapter([])),
    )
    assert res_fail["ok"] is False
    assert res_fail["execution"]["status"] == "failed"
    assert "分享链接已失效" in res_fail["message"]
    assert res_fail["linked_sync_triggered"] is False

    # 2) 跳过态：禁止伪绿 ok=True，必须透出跳过原因
    res_skip = task_drama_ops.flush_pending_quality_wait(
        task_id=skip_id,
        actor_user=actor,
        client_ip="127.0.0.1",
        account_manager=_FakeAccountManager(_FakeShareAdapter([])),
    )
    assert res_skip["ok"] is False
    assert res_skip["execution"]["status"] == "skipped"
    assert "封禁" in res_skip["message"]
    assert res_skip["linked_sync_triggered"] is False

    # 3) 成功且有新增文件：触发联动后置管线 run_drama_linked_pipeline
    linked_calls: list[dict[str, Any]] = []

    def _fake_linked_pipeline(**kwargs):
        linked_calls.append(dict(kwargs))
        return {"sync_results": [], "cas_tasks": [], "strm": {"ok": True}}

    monkeypatch.setattr(drama_linked_pipeline, "run_drama_linked_pipeline", _fake_linked_pipeline)

    ok_adapter = _FakeShareAdapter(
        [{"fid": "fl_1", "share_fid_token": "tok_fl1", "file_name": "LinkShow.S01E01.1080p.mkv", "dir": False, "size": 1200 * 1024**2}]
    )
    ok_adapter.account_name = "fake_quark_f2"
    res_link = task_drama_ops.flush_pending_quality_wait(
        task_id=link_id,
        actor_user=actor,
        client_ip="127.0.0.1",
        account_manager=_FakeAccountManager(ok_adapter),
    )
    assert res_link["ok"] is True
    assert res_link["linked_sync_triggered"] is True
    background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
    assert len(linked_calls) == 1
    assert linked_calls[0]["drama_task_uid"] == "uid_p2590_s1r_link"
    assert linked_calls[0]["source"] == "api.tasks.quality.flush_pending"
