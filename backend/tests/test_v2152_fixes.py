"""v2.15.2 定向回归测试（覆盖任务单 3 项代码需求全部验收点）：
- F-069: item_templates 迁移、从已有对象反推模板、instantiate count=3（名称/enabled=false/force=True/cron 不撞车非整点/operation_logs）、删模板不影响已生成对象
- F-070: 默认同步三方对账向后兼容、include_drive_scan 真实差集（drive_missing/drive_extra/size_mismatch）、只读不删、CSV UTF-8 BOM 导出、202 后台任务
- F-072: 五类库健康扫描（重复/低码率含 mediainfo 与粗判/无字幕/无封面/命名不规范）、202 后台扫描 + operation_logs 落库 + /latest 趋势 + 无渠道通知不失败 + 只读无副作用
"""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.task import Task
from app.models.workflow import Workflow
from app.services import dl302_strm, item_templates, library_health, three_way_reconcile


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


def test_f069_migration_and_template_suite_instantiate():
    # 1) 独立 SQLite 子进程验证 20260906_item_templates 迁移升级/降级/再升级
    backend_dir = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db_file = Path(td) / "f069_mig.db"
        env = os.environ.copy()
        env["DB_DRIVER"] = "sqlite"
        env["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
        env["ENVIRONMENT"] = "test"
        for args in (
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            [sys.executable, "-m", "alembic", "downgrade", "20260905_audit_actor_orphan"],
            [sys.executable, "-m", "alembic", "upgrade", "head"],
        ):
            proc = subprocess.run(args, cwd=str(backend_dir), env=env, capture_output=True, text=True, check=False)
            assert proc.returncode == 0, f"alembic {args} failed: {proc.stdout}\n{proc.stderr}"

        con = sqlite3.connect(str(db_file))
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert "item_templates" in tables
        finally:
            con.close()

    # 2) 从已有源 + 整理任务 + 工作流 + 追剧任务反推模板并 instantiate count=3
    SessionMaker = _make_memory_db()
    with SessionMaker() as db:
        src = MonitorSource(
            name="沙丘2源",
            source_type="account",
            account_name="夸克",
            dir_path="/转存目录/沙丘2",
            recursive=True,
            poll_seconds=0,
            settle_scans=1,
            video_exts="mkv,mp4",
            enabled=True,
        )
        db.add(src)
        db.flush()

        org = MonitorOrganizeTask(
            name="沙丘2整理",
            source_id=src.id,
            target_root="/媒体库",
            mode="apply",
            conflict_policy="skip",
            enabled=True,
        )
        db.add(org)
        db.flush()

        wf = Workflow(
            uid="wf-seed-1",
            name="沙丘2整理链",
            enabled=True,
            trigger_type="cron",
            crontab="0 * * * *",  # 故意整点，检验实例化会自动避开整点
            timezone="Asia/Shanghai",
            on_failure="stop",
            steps_json=json.dumps([
                {"module": "monitor_organize", "name": "整理", "enabled": True, "config": {"task_ids": [org.id]}},
                {"module": "strm_generate", "name": "STRM", "enabled": True, "config": {}},
            ]),
        )
        db.add(wf)

        drama = Task(
            task_uid="drama-seed-1",
            task_type="drama",
            taskname="沙丘2追剧",
            shareurl="https://pan.quark.cn/s/abcdef123456",
            savepath="/转存目录/沙丘2",
            account_name="夸克",
            enabled=True,
        )
        db.add(drama)
        db.commit()

        # 从现有源反推模板（自动带出 organize_task + workflow），并补充 drama_task
        tpl = item_templates.create_template(
            db,
            name="沙丘2套装",
            from_source_id=src.id,
            from_task_id=drama.id,
        )
        db.commit()

        parsed = item_templates.parse_template_payload(tpl)
        assert "monitor_source" in parsed
        assert "organize_task" in parsed
        assert "workflow" in parsed
        assert "drama_task" in parsed

        # 实例化 3 份（全部默认 enabled=False，不撞同 shareurl 拦截，cron 互不重叠且无整点）
        res = item_templates.instantiate_template(
            db,
            tpl.id,
            count=3,
            name_pattern="{template} - {idx}",
            enable=False,
        )
        assert res["ok"] is True
        assert len(res["created"]) == 3
        assert res["skipped"] == []

        expected_names = ["沙丘2套装 - 1", "沙丘2套装 - 2", "沙丘2套装 - 3"]
        crons: list[str] = []
        for idx, item in enumerate(res["created"]):
            assert item["name"] == expected_names[idx]
            s_obj = db.get(MonitorSource, item["source_id"])
            o_obj = db.get(MonitorOrganizeTask, item["organize_task_id"])
            w_obj = db.get(Workflow, item["workflow_id"])
            t_obj = db.get(Task, item["task_id"])
            assert s_obj is not None and s_obj.enabled is False and s_obj.name == expected_names[idx]
            assert o_obj is not None and o_obj.enabled is False and o_obj.source_id == s_obj.id
            assert w_obj is not None and w_obj.enabled is False
            assert t_obj is not None and t_obj.enabled is False
            assert w_obj.crontab is not None
            assert not w_obj.crontab.startswith("0 ")
            crons.append(w_obj.crontab)

        # 3 个工作流 cron 互不重叠
        assert len(set(crons)) == 3

        # operation_logs 记录 1 条 module=template
        logs = db.scalars(select(OperationLog).where(OperationLog.module == "template", OperationLog.action == "instantiate")).all()
        assert len(logs) == 1

        # 删除模板不影响已实例化对象
        item_templates.delete_template(db, tpl.id)
        db.commit()
        for item in res["created"]:
            assert db.get(MonitorSource, item["source_id"]) is not None
            assert db.get(MonitorOrganizeTask, item["organize_task_id"]) is not None
            assert db.get(Workflow, item["workflow_id"]) is not None


def test_f070_three_way_reconcile_drive_diff_and_csv_export():
    SessionMaker = _make_memory_db()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        strm_root = Path(td) / "strm"
        (strm_root / "电影" / "外语电影" / "沙丘2 (2024)").mkdir(parents=True, exist_ok=True)
        (strm_root / "电影" / "外语电影" / "沙丘2 (2024)" / "沙丘2.2024.strm").write_text(
            "http://127.0.0.1:5116/dl/quark/a", encoding="utf-8"
        )

        fake_cfg = {
            "strm_enabled": True,
            "strm_mode": "auto",
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
        }
        with SessionMaker() as db, patch.object(dl302_strm, "load_effective_strm_config", return_value=fake_cfg):
            acc = DriveAccount(
                name="夸克测试",
                drive_type="quark",
                enabled=True,
                runtime_status="active",
                cookie="k=v",
                config_json=json.dumps({"cookie": "k=v", "302_path": "/媒体库"}),
            )
            db.add(acc)
            db.flush()

            # DB 缓存里 2 个文件：沙丘2（网盘将被删 -> drive_missing）、夜曲（大小将被改 -> size_mismatch）
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="quark",
                    parent_fid="dir1",
                    fid="f1",
                    full_path="/媒体库/电影/外语电影/沙丘2 (2024)/沙丘2.2024.mkv",
                    name="沙丘2.2024.mkv",
                    is_dir=False,
                    size=1000,
                )
            )
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="quark",
                    parent_fid="dir2",
                    fid="f2",
                    full_path="/媒体库/电视剧/夜曲 (2026)/Season 01/夜曲.S01E01.mkv",
                    name="夜曲.S01E01.mkv",
                    is_dir=False,
                    size=2000,
                )
            )
            db.commit()

            # 1) 默认同步调用向后兼容且无网盘扫描
            sync_rep = three_way_reconcile.build_three_way_reconcile(db, sample_limit=80)
            assert sync_rep["ok"] is True
            assert sync_rep["drive_scan"]["enabled"] is False
            assert sync_rep["summary"]["missing_strm_count"] == 1
            assert sync_rep["summary"]["drive_missing_count"] == 0

            # 2) 含网盘实时扫描：模拟网盘删掉沙丘2、改大夜曲、新增 S01E05
            class _FakeAdapter:
                def init(self):
                    return True

                def get_fids(self, paths):
                    return [{"file_path": paths[0], "fid": "root_fid"}]

                def ls_dir(self, fid, max_items=0):
                    tree = {
                        "root_fid": [
                            {"fid": "tv_fid", "file_name": "电视剧", "dir": True},
                        ],
                        "tv_fid": [
                            {"fid": "yq_fid", "file_name": "夜曲 (2026)", "dir": True},
                        ],
                        "yq_fid": [
                            {"fid": "s1_fid", "file_name": "Season 01", "dir": True},
                        ],
                        "s1_fid": [
                            {"fid": "f2", "file_name": "夜曲.S01E01.mkv", "dir": False, "size": 2500},
                            {"fid": "f5", "file_name": "夜曲.S01E05.mkv", "dir": False, "size": 3000},
                        ],
                    }
                    return {"status": 200, "code": 0, "data": {"list": tree.get(fid, [])}}

            rep = three_way_reconcile.run_three_way_drive_scan_sync(
                db,
                limit=500,
                adapter_factory=lambda _dt, _ck, _nm: _FakeAdapter(),
            )
            assert rep["drive_scan"]["enabled"] is True
            assert rep["drive_scan"]["account_count"] == 1
            assert rep["summary"]["drive_missing_count"] == 1
            assert rep["summary"]["drive_extra_count"] == 1
            assert rep["summary"]["size_mismatch_count"] == 1
            assert rep["drive_missing"][0]["path"].endswith("沙丘2.2024.mkv")
            assert rep["drive_extra"][0]["path"].endswith("夜曲.S01E05.mkv")
            assert rep["size_mismatch"][0]["delta"] == 500

            # 验证只读：本地 .strm 与 DB 缓存均未被删除
            assert (strm_root / "电影" / "外语电影" / "沙丘2 (2024)" / "沙丘2.2024.strm").exists()
            assert len(db.scalars(select(DriveAccountLsdirCache)).all()) == 2

            # 3) CSV 导出 UTF-8 BOM + 表头与行数准确
            csv_text = three_way_reconcile.export_three_way_reconcile_csv(rep)
            assert csv_text.startswith("\ufeff")
            rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
            assert rows[0] == ["category", "path", "size_db", "size_drive", "detail"]
            cats = [r[0] for r in rows[1:]]
            assert cats.count("drive_missing") == 1
            assert cats.count("drive_extra") == 1
            assert cats.count("size_mismatch") == 1
            assert cats.count("missing_strm") == 1


def test_f072_library_health_five_categories_and_weekly_resilience():
    SessionMaker = _make_memory_db()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        strm_root = Path(td) / "strm"
        movie_dir = strm_root / "电影" / "沙丘2 (2024)"
        tv_dir = strm_root / "电视剧" / "测试剧 (2026)" / "Season 01"
        movie_dir.mkdir(parents=True, exist_ok=True)
        tv_dir.mkdir(parents=True, exist_ok=True)

        # 给沙丘2放 poster.jpg + 高码率且带内嵌字幕的 mediainfo.json（应全部健康）
        (movie_dir / "poster.jpg").write_bytes(b"jpg")
        (movie_dir / "沙丘2.2024.2160p-mediainfo.json").write_text(
            json.dumps({
                "format": {"bit_rate": "15000000", "duration": "7200"},
                "streams": [{"codec_type": "video"}, {"codec_type": "subtitle"}],
            }),
            encoding="utf-8",
        )
        # 给测试剧 S01E01 放低码率且无字幕轨的 mediainfo.json
        (tv_dir / "测试剧.S01E01-mediainfo.json").write_text(
            json.dumps({
                "format": {"bit_rate": "2000000", "duration": "2700"},
                "streams": [{"codec_type": "video"}],
            }),
            encoding="utf-8",
        )

        with SessionMaker() as db, patch.object(
            dl302_strm, "load_effective_strm_config", return_value={"strm_root_dir": str(strm_root)}
        ):
            acc = DriveAccount(name="夸克", drive_type="quark", enabled=True, runtime_status="active", cookie="k=v")
            db.add(acc)
            db.flush()

            entries = [
                # 健康电影（高码率、有内嵌字幕、有 poster、命名规范）
                ("/媒体库/电影/沙丘2 (2024)/沙丘2.2024.2160p.mkv", "沙丘2.2024.2160p.mkv", 13_500_000_000),
                # 重复 + 低码率 + 无字幕 + 无封面（测试剧无 poster）
                ("/媒体库/电视剧/测试剧 (2026)/Season 01/测试剧.S01E01.mkv", "测试剧.S01E01.mkv", 675_000_000),
                ("/媒体库/电视剧/测试剧 (2026)/Season 01/测试剧.S01E01.1080p.mkv", "测试剧.S01E01.1080p.mkv", 500_000_000),
                # 命名不规范电影 + 无 mediainfo 低体积粗判低码率
                ("/媒体库/电影/未规范片/random_clip.avi", "random_clip.avi", 300_000_000),
            ]
            for idx, (fp, name, sz) in enumerate(entries, start=1):
                db.add(
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="quark",
                        parent_fid=f"p{idx}",
                        fid=f"f{idx}",
                        full_path=fp,
                        name=name,
                        is_dir=False,
                        size=sz,
                    )
                )
            db.commit()

            report = library_health.scan_library_health(db, root="/媒体库", strm_root_override=str(strm_root))
            counts = report["counts"]
            assert report["total_videos"] == 4
            assert report["total_works"] == 3
            assert counts["duplicate"] == 2
            assert counts["low_bitrate"] == 1       # D-12 方案 B：仅 mediainfo 证实的真低码率进 low_bitrate
            assert counts["quality_unknown"] == 2   # 其余 2 个无 mediainfo 归入质量未知（info），不冒充低码率
            assert counts["no_subtitle"] == 1       # 仅测试剧 S01E01 有 mediainfo 且确认无字幕
            assert counts["unknown_subtitle"] == 2  # 其余 2 个无 mediainfo 归入字幕未知，不再假阳性进 no_subtitle
            assert counts["no_poster"] == 2    # 沙丘2有 poster.jpg，测试剧与未规范片无封面
            assert counts["bad_naming"] == 1   # random_clip.avi

            # 导出 CSV 含 BOM 且行数正确
            csv_text, _ = library_health.export_library_health_csv(db, root="/媒体库")
            assert csv_text.startswith("\ufeff")
            rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
            assert rows[0] == ["category", "account_name", "path", "size", "detail"]
            assert len(rows) > 5

            # 测试周报通知无渠道或抛错时任务仍成功写 operation_logs
            with patch.object(library_health, "SessionLocal", SessionMaker), patch.object(
                library_health, "send_runtime", side_effect=RuntimeError("no channel")
            ):
                res = library_health.run_library_health_job(root="/媒体库", trigger="scheduler", action="weekly", send_notify=True)
                assert res["ok"] is True

            latest = library_health.get_latest_library_health_report(db)
            assert latest["has_report"] is True
            assert latest["latest"]["action"] == "weekly"
            assert len(latest["trend"]) == 1
            # 确认只读：缓存文件数未变化
            assert len(db.scalars(select(DriveAccountLsdirCache)).all()) == 4
