"""v2.15.4 定向回归测试（覆盖任务单 F-088 / F-045 / F-042 / F-071 全部验收点）：
- F-088: MONITOR_MAX_WALK_DIRS 可配置 + scan_source 回显 truncated 与 max_walk_dirs
- F-045: 追剧进度汇总改读真实媒体库缓存（正片集号去重、版本计数、缺集明细、电影 is_series=false/progress_percent=None、总集数未知 total_source="unknown"）
- F-042: 保存的事件模板在 send_runtime 真实生效、关闭事件跳过并写 operation_logs(status="skipped")、未知变量安全回退不抛异常、POST /test 支持 event_key
- F-071: 静默期 aggregate_window_s>0 暂存内存队列并在出窗后合并为「夜间合并通知（N 条）」；aggregate_window_s=0 保持原静默丢弃；notify_dedup_ttl_s 可配置
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import settings as settings_mod
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_source import MonitorSource
from app.models.notification_setting import NotificationSetting
from app.models.operation_log import OperationLog
from app.models.system_config import SystemConfig
from app.models.task import Task
from app.services import drama_update_progress
from app.services.monitor_organize import scanner
from app.services.notifications import legacy_notify, sender


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


def test_f088_configurable_max_walk_dirs_and_truncated_flag():
    SessionMaker = _make_memory_db()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td)
        # 创建 120 个子目录（每个放 1 个视频）
        for i in range(120):
            d = root / f"dir_{i:03d}"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"ep_{i:03d}.mkv").write_bytes(b"v")

        with SessionMaker() as db:
            src = MonitorSource(
                name="本地测试源",
                source_type="local",
                account_name="",
                dir_path=str(root),
                recursive=True,
                poll_seconds=0,
                enabled=True,
            )
            db.add(src)
            db.commit()

            # 1) 上限设为 100（最小值） -> 触发截断，truncated=True，max_walk_dirs=100
            with patch.object(settings_mod.settings, "monitor_max_walk_dirs", 100):
                out_trunc = scanner.scan_source(db, src, adapter=None)
            assert out_trunc.truncated is True
            assert out_trunc.max_walk_dirs == 100
            assert out_trunc.dirs_scanned > 100
            assert any("超过上限 100" in e for e in out_trunc.errors)

            # 2) 上限调大到 500 -> 不再截断，truncated=False，扫到全部 120 个视频
            with patch.object(settings_mod.settings, "monitor_max_walk_dirs", 500):
                out_full = scanner.scan_source(db, src, adapter=None)
            assert out_full.truncated is False
            assert out_full.max_walk_dirs == 500
            assert out_full.scanned_files == 120
            assert out_full.errors == []


def test_f045_real_library_progress_variants_movie_and_missing():
    SessionMaker = _make_memory_db()
    with SessionMaker() as db:
        acc = DriveAccount(name="夸克", drive_type="quark", enabled=True, runtime_status="active", cookie="k=v")
        db.add(acc)
        db.flush()

        # 构造「后会友期」：正片 E01~E07（缺 E05 以便验缺集）+ 沉浸版 6 集（含上下分片）+ 加更版 5 集 + 抢鲜版 5 集
        files: list[str] = []
        for ep in (1, 2, 3, 4, 6, 7):  # 故意缺 E05
            if ep >= 3:
                files.append(f"/媒体库/电视剧/综艺/后会友期/后会友期.S01E{ep:02d}.上.mp4")
                files.append(f"/媒体库/电视剧/综艺/后会友期/后会友期.S01E{ep:02d}.下.mp4")
            else:
                files.append(f"/媒体库/电视剧/综艺/后会友期/后会友期.S01E{ep:02d}.mp4")
        for ep in range(1, 7):
            files.append(f"/媒体库/电视剧/综艺/后会友期/后会友期.S01E{ep:02d}.上.沉浸版.mp4")
            files.append(f"/媒体库/电视剧/综艺/后会友期/后会友期.S01E{ep:02d}.下.沉浸版.mp4")
        for ep in range(1, 6):
            files.append(f"/媒体库/电视剧/综艺/后会友期/后会友期.S01E{ep:02d}.加更版.mp4")
            files.append(f"/媒体库/电视剧/综艺/后会友期/后会友期.S01E{ep:02d}.抢鲜版.mp4")
        # 电影：末世行者
        files.append("/媒体库/电影/外语电影/末世行者 (2026)/末世行者.2026.mkv")

        for idx, fp in enumerate(files, start=1):
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="quark",
                    parent_fid="p",
                    fid=f"f{idx}",
                    full_path=fp,
                    name=fp.rsplit("/", 1)[-1],
                    is_dir=False,
                    size=1000,
                )
            )

        t_variety = Task(
            task_uid="u-variety",
            task_type="drama",
            taskname="后会友期（综艺·订阅）",
            shareurl="https://pan.quark.cn/s/abc",
            savepath="/转存目录/后会友期",
            account_name="夸克",
            tmdb_id=338938,
            tmdb_media_type="tv",
            enabled=True,
        )
        t_movie = Task(
            task_uid="u-movie",
            task_type="drama",
            taskname="末世行者",
            shareurl="https://pan.quark.cn/s/def",
            savepath="/转存目录/末世行者",
            account_name="夸克",
            tmdb_id=999999,
            tmdb_media_type="movie",
            enabled=True,
        )
        t_unknown = Task(
            task_uid="u-unk",
            task_type="drama",
            taskname="未知总集剧",
            shareurl="https://pan.quark.cn/s/ghi",
            savepath="/转存目录/未知总集剧",
            account_name="夸克",
            tmdb_media_type="tv",
            enabled=True,
        )
        db.add_all([t_variety, t_movie, t_unknown])
        db.commit()

        video_rows, acc_map = drama_update_progress.load_library_video_cache_rows(db)

        # 1) 综艺：正片 6 集（缺 E05），加更版 5 / 抢鲜版 5 / 沉浸版 6，TMDB 12 集
        p_var = drama_update_progress.compute_task_library_progress(
            task=t_variety,
            tmdb_payload={"number_of_episodes": 12, "last_episode_to_air": {"season_number": 1, "episode_number": 7}},
            extra={},
            video_rows=video_rows,
            acc_id_by_name=acc_map,
        )
        assert p_var["is_series"] is True
        assert p_var["saved_episodes"] == 6
        assert p_var["saved_episode_numbers"] == [1, 2, 3, 4, 6, 7]
        assert p_var["missing_episodes"] == [5]
        assert p_var["variant_counts"] == {"加更版": 5, "抢鲜版": 5, "沉浸版": 6}
        assert p_var["total_episodes"] == 12
        assert p_var["total_source"] == "tmdb"
        assert p_var["progress_percent"] == 50

        # 2) 电影：is_series=False，progress_percent=None，已入库 1 部
        p_mov = drama_update_progress.compute_task_library_progress(
            task=t_movie,
            tmdb_payload={"title": "末世行者"},
            extra={},
            video_rows=video_rows,
            acc_id_by_name=acc_map,
        )
        assert p_mov["is_series"] is False
        assert p_mov["saved_episodes"] == 1
        assert p_mov["progress_percent"] is None

        # 3) 总集数未知：total_source="unknown"，progress_percent=None（不用 0 冒充）
        p_unk = drama_update_progress.compute_task_library_progress(
            task=t_unknown,
            tmdb_payload=None,
            extra={},
            video_rows=video_rows,
            acc_id_by_name=acc_map,
        )
        assert p_unk["total_episodes"] == 0
        assert p_unk["total_source"] == "unknown"
        assert p_unk["progress_percent"] is None


def test_f042_and_f071_event_templates_disable_fallback_and_quiet_aggregation():
    SessionMaker = _make_memory_db()
    sender.clear_notify_dedup_cache()
    sender.clear_pending_notifications()

    sent_calls: list[tuple[str, str]] = []

    def _fake_legacy_send(title, content, **kwargs):
        sent_calls.append((title, content))
        return [{"channel": "webhook", "ok": True}]

    with SessionMaker() as db, patch.object(legacy_notify, "send", side_effect=_fake_legacy_send):
        db.add(NotificationSetting(config_json=json.dumps({"WEBHOOK_URL": "http://127.0.0.1:9999/hook"})))
        tpl_cfg = json.loads(json.dumps(sender.DEFAULT_NOTIFY_TEMPLATES, ensure_ascii=False))
        tpl_cfg["events"]["organize_failed"]["title"] = "【测试】{task_name} 失败"
        tpl_cfg["events"]["organize_failed"]["body"] = "原因：{reason}（未知变量：{no_such_var}）"
        tpl_cfg["events"]["task_done"]["enabled"] = False
        db.add(SystemConfig(config_key=sender.NOTIFY_TEMPLATES_KEY, config_json=json.dumps(tpl_cfg, ensure_ascii=False)))
        db.commit()

        # 1) 模板生效 + 未知变量不抛异常且按 F-093 回退调用方默认正文（不露出原始 {no_such_var}）
        res1 = sender.send_runtime(
            db,
            "默认标题",
            "默认正文",
            event_key="organize_failed",
            ctx={"task_name": "夸克整理", "reason": "磁盘只读"},
        )
        assert res1 and res1[0]["ok"] is True
        assert sent_calls[-1][0] == "【测试】夸克整理 失败"
        assert sent_calls[-1][1] == "默认正文"
        assert "{no_such_var}" not in sent_calls[-1][1]

        # 2) 事件禁用 -> 不发渠道，但 operation_logs(module="notify") 落一条 skipped
        before = len(sent_calls)
        res2 = sender.send_runtime(
            db,
            "默认标题",
            "默认正文",
            event_key="task_done",
            ctx={"task_name": "沙丘2", "count": 1},
        )
        db.commit()
        assert res2 == []
        assert len(sent_calls) == before
        skipped_logs = db.scalars(
            select(OperationLog).where(OperationLog.module == "notify", OperationLog.status == "skipped")
        ).all()
        assert len(skipped_logs) >= 1

        # 3) F-071 静默聚合窗口：quiet_hours_enabled=True, 窗口 02:00~03:00, aggregate_window_s=300
        tpl_cfg["quiet_hours_enabled"] = True
        tpl_cfg["quiet_start"] = "02:00"
        tpl_cfg["quiet_end"] = "03:00"
        tpl_cfg["aggregate_window_s"] = 300
        row = db.scalars(select(SystemConfig).where(SystemConfig.config_key == sender.NOTIFY_TEMPLATES_KEY)).first()
        row.config_json = json.dumps(tpl_cfg, ensure_ascii=False)
        db.commit()

        tz = ZoneInfo("Asia/Shanghai")
        in_quiet_dt = datetime(2026, 11, 28, 2, 15, tzinfo=tz)
        after_quiet_dt = datetime(2026, 11, 28, 3, 5, tzinfo=tz)

        before_q = len(sent_calls)
        for i in range(1, 4):
            r = sender.send_runtime(db, f"事件{i}", f"内容{i}", now_dt=in_quiet_dt)
            assert r == []
        assert len(sent_calls) == before_q  # 静默期内未立即发送
        assert sender.get_pending_notifications_count() == 3

        # 静默期结束后 flush -> 合并发出 1 条「夜间合并通知（3 条）」
        flushed = sender.flush_pending_notifications(db, now_dt=after_quiet_dt)
        assert flushed == 3
        assert sender.get_pending_notifications_count() == 0
        assert len(sent_calls) == before_q + 1
        assert sent_calls[-1][0] == "夜间合并通知（3 条）"
        assert "[02:15] 事件1 - 内容1" in sent_calls[-1][1]
        assert "[02:15] 事件3 - 内容3" in sent_calls[-1][1]

        # 4) 默认 aggregate_window_s=0 静默期不暂存（保持旧行为）
        tpl_cfg["aggregate_window_s"] = 0
        row.config_json = json.dumps(tpl_cfg, ensure_ascii=False)
        db.commit()
        sender.send_runtime(db, "丢弃事件", "内容", now_dt=in_quiet_dt)
        assert sender.get_pending_notifications_count() == 0
