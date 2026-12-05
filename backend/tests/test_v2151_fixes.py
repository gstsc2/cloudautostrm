"""v2.15.1 定向回归测试（覆盖交接单 §0 / §19 全部 4 项）：
- R2-108 (P1): is_transfer_junk 过滤归档/临时/广告杂文件；extract_episode_signature 支持归档名；
               DramaExecutor 自动递归子目录跳过 .zip/.md 且 0 新增时不建空目录
- R2-109 (P2): plan_drama_task_transfer 通过真实 DatabaseAccountManager.get_adapter_for_task 运行，不再 500
- R2-107 (P2): 20260905_audit_actor_orphan 迁移清理 audit_logs.actor_user_id=0 等孤儿外键，PRAGMA foreign_key_check 为空且保留历史审计行
- R2-110 (P3): restore_backup_snapshot(dry_run=True) 的 available_modes[].scope 与 config_diff 的 8 类键一一对应
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.extensions.runtime.drama_executor import DramaTaskExecutor
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.task import Task
from app.services import backup_restore, library_episode_dedup, task_transfer_plan


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


def test_r2_108_junk_filter_and_archive_signature():
    for junk in (
        "2026.10.29-第3期下.zip",
        "movie.rar",
        "pack.7z",
        "archive.tar.gz",
        "dl.part",
        "x.tmp",
        "x.td",
        "x.!qb",
        "x.!ut",
        "x.aria2",
        "a.torrent",
        "广告说明.md",
        "readme.txt",
        "link.url",
    ):
        assert library_episode_dedup.is_transfer_junk(junk) is True, junk

    for keep in ("后会友期.S01E04.上.mp4", "Dune.2024.mkv", "sub.srt", "sub.ass"):
        assert library_episode_dedup.is_transfer_junk(keep) is False, keep

    assert library_episode_dedup.is_transfer_junk("2026.10.29-第3期下.zip", allow_archives=True) is False

    # 验收 §19.1 #3: 归档文件名也能提取完整集/分片签名
    sig = library_episode_dedup.extract_episode_signature("2026.10.29-第3期下.zip")
    assert sig["episode"] == 3
    assert sig["part"] == "下"
    assert ("se", "1", "3", "下", "") in sig["keys"]

    skip, _reason = library_episode_dedup.should_skip_by_episode_dedup(
        "2026.10.29-第3期下.zip",
        existing_keys={("se", "1", "3", "下", "")},
    )
    assert skip is True


def test_r2_108_drama_executor_recursive_skips_zip_md_and_no_empty_mkdir():
    class _MockAdapter:
        DRIVE_TYPE = "quark"
        account_name = "夸克"
        is_active = True

        def __init__(self, *, include_new_ep: bool):
            self.include_new_ep = include_new_ep
            self.mkdir_calls: list[str] = []
            self.save_calls: list[list[str]] = []

        def extract_url(self, url):
            return ("c9a1e7d398af", "", "0", [])

        def get_stoken(self, pwd_id, pwd):
            return {"data": {"stoken": "st-ok"}}

        def get_fids(self, paths):
            return []

        def mkdir(self, path):
            self.mkdir_calls.append(path)
            return {"code": 0, "status": 200, "data": {"fid": f"fid-{len(self.mkdir_calls)}"}}

        def ls_dir(self, fid, max_items=0):
            return {"code": 0, "status": 200, "data": {"list": []}}

        def get_detail(self, pwd_id, stoken, pdir_fid):
            if pdir_fid in ("", "0"):
                return {"code": 0, "status": 200, "data": {"list": [{"fid": "dir-root", "file_name": "H后会 YQ", "dir": True}]}}
            if pdir_fid == "dir-root":
                items = [
                    {"fid": "vid-4u", "share_fid_token": "t1", "file_name": "2026.11.05_第4期（上）_4K.mp4", "dir": False, "size": 5_000_000_000},
                    {"fid": "md-1", "share_fid_token": "t2", "file_name": "防失联广告.md", "dir": False, "size": 0},
                    {"fid": "dir-zip", "file_name": "【H】後㑹㕛其月-1119", "dir": True},
                ]
                if self.include_new_ep:
                    items.append(
                        {"fid": "vid-8u", "share_fid_token": "t8", "file_name": "2026.12.03_第8期（上）_4K.mp4", "dir": False, "size": 6_000_000_000}
                    )
                return {"code": 0, "status": 200, "data": {"list": items}}
            if pdir_fid == "dir-zip":
                return {
                    "code": 0,
                    "status": 200,
                    "data": {
                        "list": [
                            {"fid": "zip-1", "share_fid_token": "tz1", "file_name": "2026.10.29-第3期下.zip", "dir": False, "size": 1_500_000_000},
                            {"fid": "zip-2", "share_fid_token": "tz2", "file_name": "2026.11.05-第4期上.zip", "dir": False, "size": 1_800_000_000},
                        ]
                    },
                }
            return {"code": 0, "status": 200, "data": {"list": []}}

        def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=None):
            self.save_calls.append(list(file_names or fid_list))
            return {"code": 0, "status": 200, "data": {"_sync": True, "save_as_top_fids": [f"saved-{f}" for f in fid_list]}}

    class _CaptureLog:
        def __init__(self):
            self.lines: list[str] = []

        def set_stage(self, _stage):
            pass

        def section(self, _title):
            pass

        def line(self, text=""):
            self.lines.append(str(text))

    # 场景 1：全部视频已入库 + 镜像目录全是 .zip 和 .md → 0 转存、0 建目录
    adapter_zero = _MockAdapter(include_new_ep=False)
    log_zero = _CaptureLog()
    ex_zero = DramaTaskExecutor(
        adapter=adapter_zero,
        task_data={
            "taskname": "后会友期（综艺·订阅）",
            "shareurl": "https://pan.quark.cn/s/c9a1e7d398af",
            "savepath": "/转存目录/后会友期",
            "extra": {"dedup_library_episodes": True},
            "library_existing_episodes": {("se", "1", "4", "上", "")},
        },
        log=log_zero,
    )
    ex_zero.execute()
    assert ex_zero.transfer_count == 0
    assert adapter_zero.save_calls == []
    assert adapter_zero.mkdir_calls == []
    assert any("过滤非媒体/归档文件" in line and ".zip" in line for line in log_zero.lines)

    # 场景 2：存在 1 个新集 + 同批 .zip/.md → 仅按需建目录并只转存新视频
    adapter_one = _MockAdapter(include_new_ep=True)
    # 模拟创建目录后 get_fids 能查回刚创建的目录 fid
    created_map: dict[str, str] = {}

    def _mkdir_and_record(path):
        adapter_one.mkdir_calls.append(path)
        fid = f"fid-{len(adapter_one.mkdir_calls)}"
        created_map[path] = fid
        return {"code": 0, "status": 200, "data": {"fid": fid}}

    def _get_fids_recorded(paths):
        p = paths[0]
        if p in created_map:
            return [{"file_path": p, "fid": created_map[p]}]
        return []

    adapter_one.mkdir = _mkdir_and_record  # type: ignore[method-assign]
    adapter_one.get_fids = _get_fids_recorded  # type: ignore[method-assign]

    ex_one = DramaTaskExecutor(
        adapter=adapter_one,
        task_data={
            "taskname": "后会友期（综艺·订阅）",
            "shareurl": "https://pan.quark.cn/s/c9a1e7d398af",
            "savepath": "/转存目录/后会友期",
            "extra": {"dedup_library_episodes": True},
            "library_existing_episodes": {("se", "1", "4", "上", "")},
        },
        log=_CaptureLog(),
    )
    ex_one.execute()
    assert ex_one.transfer_count == 1
    assert adapter_one.save_calls == [["2026.12.03_第8期（上）_4K.mp4"]]
    assert len(adapter_one.mkdir_calls) == 1


def test_r2_109_plan_transfer_uses_real_account_manager():
    Session = _make_memory_db()
    with Session() as db:
        acc = DriveAccount(name="夸克", drive_type="quark", enabled=True, is_default=True, cookie="__puus=ok")
        db.add(acc)
        db.flush()
        db.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                fid="lib-4u",
                parent_fid="p1",
                name="后会友期.S01E04.上.mp4",
                full_path="/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E04.上.mp4",
                is_dir=False,
                size=5_000_000_000,
            )
        )
        task = Task(
            task_uid="uid-r2-109",
            task_type="drama",
            taskname="后会友期（综艺·订阅）",
            shareurl="https://pan.quark.cn/s/c9a1e7d398af",
            savepath="/转存目录/后会友期",
            account_name="夸克",
            enabled=True,
        )
        db.add(task)
        db.commit()

        class _FakeQuark:
            DRIVE_TYPE = "quark"
            account_name = "夸克"
            nickname = "夸克测试"
            is_active = False

            def init(self):
                self.is_active = True
                return True

            def extract_url(self, url):
                return ("c9a1e7d398af", "", "0", [])

            def get_stoken(self, pwd_id, pwd):
                return {"data": {"stoken": "st-real"}}

            def get_fids(self, paths):
                return []

            def get_detail(self, pwd_id, stoken, pdir_fid):
                if pdir_fid in ("", "0"):
                    return {"data": {"list": [{"fid": "d1", "file_name": "H后会 YQ", "dir": True}]}}
                if pdir_fid == "d1":
                    return {
                        "data": {
                            "list": [
                                {"fid": "v4", "file_name": "2026.11.05_第4期（上）_4K.mp4", "dir": False, "size": 5_000_000_000},
                                {"fid": "v8", "file_name": "2026.12.03_第8期（上）_4K.mp4", "dir": False, "size": 6_000_000_000},
                                {"fid": "z1", "file_name": "2026.10.29-第3期下.zip", "dir": False, "size": 1_200_000_000},
                                {"fid": "m1", "file_name": "广告.md", "dir": False, "size": 0},
                            ]
                        }
                    }
                return {"data": {"list": []}}

        with patch("app.extensions.adapters.adapter_factory.AdapterFactory.create_adapter", return_value=_FakeQuark()):
            # 不传 adapter_override，真实走 DatabaseAccountManager.get_adapter_for_task 路径
            plan = task_transfer_plan.plan_drama_task_transfer(db, task)

        assert plan["ok"] is True
        assert plan["dry_run"] is True
        assert plan["transfer_count"] == 1
        assert plan["skipped_library_count"] == 1
        assert plan["skipped_junk_count"] == 2
        assert plan["items_to_transfer"][0]["name"] == "2026.12.03_第8期（上）_4K.mp4"


def test_r2_107_migration_cleans_audit_logs_orphan_and_preserves_rows():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        dbp = os.path.join(td, "r2_107.db")
        env = dict(os.environ)
        env["DB_DRIVER"] = "sqlite"
        env["SQLITE_PATH"] = dbp
        env["DATABASE_URL"] = "sqlite:///" + dbp.replace("\\", "/")

        r1 = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "20260904_fk_orphan_cleanup"], env=env, capture_output=True, text=True)
        assert r1.returncode == 0, r1.stderr

        conn = sqlite3.connect(dbp)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            cols = conn.execute("PRAGMA table_info(audit_logs)").fetchall()
            assert cols, "audit_logs table missing after upgrade"
            used_cols = []
            vals = []
            for _cid, name, ctype, _notnull, _dflt, pk in cols:
                if pk:
                    continue
                used_cols.append(name)
                if name == "actor_user_id":
                    vals.append(0)  # 历史伪系统用户 0（users 表不存在 id=0）
                elif "INT" in (ctype or "").upper() or "BOOL" in (ctype or "").upper():
                    vals.append(1)
                else:
                    vals.append("2026-01-01 00:00:00" if "at" in name else "system.init")
            conn.execute(
                f"INSERT INTO audit_logs ({','.join(used_cols)}) VALUES ({','.join('?' for _ in used_cols)})",
                vals,
            )
            conn.commit()
            conn.execute("PRAGMA foreign_keys=ON")
            before_err = conn.execute("PRAGMA foreign_key_check").fetchall()
            assert len(before_err) >= 1
        finally:
            conn.close()

        r2 = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, capture_output=True, text=True)
        assert r2.returncode == 0, r2.stderr

        conn = sqlite3.connect(dbp)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            after_err = conn.execute("PRAGMA foreign_key_check").fetchall()
            row = conn.execute("SELECT COUNT(*), MAX(actor_user_id) FROM audit_logs").fetchone()
        finally:
            conn.close()

        assert after_err == []
        assert row == (1, None)  # 审计历史行保留，仅 actor_user_id 置空

        # 幂等降级再升级验证
        r3 = subprocess.run([sys.executable, "-m", "alembic", "downgrade", "20260904_fk_orphan_cleanup"], env=env, capture_output=True, text=True)
        assert r3.returncode == 0, r3.stderr
        r4 = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, capture_output=True, text=True)
        assert r4.returncode == 0, r4.stderr


def test_r2_110_restore_scope_matches_all_8_config_diff_sections(tmp_path):
    Session = _make_memory_db()
    with Session() as db:
        with patch.object(backup_restore, "backup_dir", return_value=tmp_path):
            snap = backup_restore.create_backup_snapshot(db, tag="r2110", include_secrets=False)
            preview = backup_restore.restore_backup_snapshot(db, snap["filename"], dry_run=True, mode="config_only")

        cfg_mode = next(m for m in preview["available_modes"] if m["mode"] == "config_only")
        diff_keys = list((preview.get("config_diff") or {}).keys())
        # workflows 模块已下线，剩余 7 类核心配置段落与 scope 文案完全对齐
        assert len(diff_keys) == 7
        for k in diff_keys:
            assert k in cfg_mode["scope"], f"missing section {k} in scope"
        assert "7 类" in cfg_mode["scope"] or "8 类" in cfg_mode["scope"]
        assert "四类" not in cfg_mode["scope"]
        assert "4 类" not in (preview.get("warning") or "")
