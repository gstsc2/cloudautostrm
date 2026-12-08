"""v2.25.0 验收测试（7 项交付全覆盖）：
- R2-146: 123 网盘 ls_dir 跟随 next 游标翻页合并 + max_items 截断 + metadata._total 累计
- R2-147: 光鸭适配器 _throttle_request() 节流（连续两次请求间隔 >= 0.05s）
- R2-150: 天翼 delete() 按文件数动态轮询上限 + 超时前最终复核（先忙后成功不抛错 / 一直忙含 taskId）
- R2-148: base_adapter._request_with_retry() 2次503+1次200 成功且打 2 条 warning；3次503 抛异常尝试 3 次
- R2-151 / R2-149: 删除语义分级（quark=recycle/supports_recycle=True，cloud189=permanent/supports_recycle=False，baidu=unknown），permanent 模式文案含「永久删除」不含「回收站」
- R2-152: 天翼软删除完整闭环（删→move至/_回收/日期/... + 重名__fid防覆盖→trash列表source="soft_delete"→restore反向move+restored_at→到期purge调用delete()+purged_at→夸克回归native→Alembic单head可逆迁移）
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from alembic.config import Config
from alembic.script import ScriptDirectory
import requests
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.extensions.adapters.baidu_adapter import BaiduAdapter
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.adapters.guangya_adapter import GuangyaAdapter
from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.adapters.uc_adapter import UCAdapter
from app.models.drive_account import DriveAccount
from app.models.soft_delete_item import SoftDeleteItem
from app.services import drive_trash


def _make_session(tmp_path: Path):
    db_path = tmp_path / "v2250.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal


# ---------------------------------------------------------------- R2-146: 123 网盘翻页


def test_r2_146_pan123_ls_dir_paginates_following_next_cursor():
    adapter = Pan123Adapter(cookie="", no_login=True)
    calls: list[dict] = []

    def _fake_request(method, path, *, params=None, **kwargs):
        calls.append(dict(params or {}))
        nxt = str((params or {}).get("next") or "0")
        if nxt == "0":
            return {
                "code": 0,
                "data": {
                    "Next": "cursor_page_2",
                    "InfoList": [
                        {"FileId": 101, "FileName": "ep01.mkv", "Type": 0, "Size": 1000},
                        {"FileId": 102, "FileName": "ep02.mkv", "Type": 0, "Size": 2000},
                    ],
                },
            }
        if nxt == "cursor_page_2":
            return {
                "code": 0,
                "data": {
                    "Next": "-1",
                    "InfoList": [
                        {"FileId": 103, "FileName": "ep03.mkv", "Type": 0, "Size": 3000},
                    ],
                },
            }
        raise AssertionError(f"unexpected next={nxt}")

    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_request", side_effect=_fake_request),
    ):
        res = adapter.ls_dir("0")
        assert res["code"] == 0
        items = res["data"]["list"]
        assert len(items) == 3
        assert [i["fid"] for i in items] == ["101", "102", "103"]
        assert res["metadata"]["_total"] == 3
        assert len(calls) == 2
        assert calls[0]["next"] == "0"
        assert calls[1]["next"] == "cursor_page_2"

        # 校验 max_items 截断
        res_cap = adapter.ls_dir("0", max_items=2)
        assert len(res_cap["data"]["list"]) == 2
        assert res_cap["metadata"]["_total"] == 2


# ---------------------------------------------------------------- R2-147: 光鸭节流


def test_r2_147_guangya_throttles_consecutive_requests():
    adapter = GuangyaAdapter(cookie="", no_login=True)
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.raise_for_status.return_value = None
    fake_resp.json.return_value = {"code": 0, "data": {}}

    sleeps: list[float] = []
    fake_now = {"t": 100.0}

    def _fake_monotonic():
        return fake_now["t"]

    def _fake_sleep(dt: float):
        sleeps.append(dt)
        fake_now["t"] += dt

    with (
        patch("app.extensions.adapters.base_adapter.time.monotonic", side_effect=_fake_monotonic),
        patch("app.extensions.adapters.base_adapter.time.sleep", side_effect=_fake_sleep),
        patch.object(adapter._client._session, "request", return_value=fake_resp),
    ):
        adapter._client._request("GET", "https://api.guangyapan.com/ping")
        # 紧接着 1ms 后发第二次请求，必须被节流至少 ~0.05s
        fake_now["t"] += 0.001
        adapter._client._request("GET", "https://api.guangyapan.com/ping")

    assert len(sleeps) == 1
    assert sleeps[0] >= 0.049


# ---------------------------------------------------------------- R2-150: 天翼删除动态轮询上限


def test_r2_150_cloud189_delete_busy_then_success_and_timeout_with_task_id():
    adapter = Cloud189Adapter(cookie="ssoncookie=dummy", no_login=True)

    # 1. 先忙后成功（哪怕在最后一次复核才成功也不抛错）
    polls = {"n": 0}

    def _check_busy_then_ok(_t, _tid):
        polls["n"] += 1
        # 前 120 次均在运行，第 121 次超时前最终复核返回 4（成功）
        return {"taskStatus": 4 if polls["n"] >= 121 else 1}

    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_get_file_info", side_effect=[{"fileId": "f1", "fileName": "a.mkv", "isFolder": 0}, None, None]),
        patch.object(adapter, "_open_batch_create_task", return_value="TASK-OK-99"),
        patch.object(adapter, "_open_batch_check_task", side_effect=_check_busy_then_ok),
        patch("app.extensions.adapters.cloud189_adapter.time.sleep", return_value=None),
    ):
        res_ok = adapter.delete(["f1"])
        assert res_ok["code"] == 0
        assert polls["n"] == 121

    # 2. 一直忙 → 返回失败且错误文案包含 taskId 与已等待秒数
    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_get_file_info", return_value={"fileId": "f2", "fileName": "b.mkv", "isFolder": 0}),
        patch.object(adapter, "_open_batch_create_task", return_value="TASK-TIMEOUT-42"),
        patch.object(adapter, "_open_batch_check_task", return_value={"taskStatus": 1}),
        patch("app.extensions.adapters.cloud189_adapter.time.sleep", return_value=None),
    ):
        res_fail = adapter.delete(["f2"])
        assert res_fail["code"] == 1
        assert "TASK-TIMEOUT-42" in res_fail["message"]
        assert "已等待=" in res_fail["message"]


# ---------------------------------------------------------------- R2-148: 统一重试


def test_r2_148_request_with_retry_succeeds_after_two_503_and_raises_after_three(caplog):
    adapter = BaiduAdapter(cookie="", no_login=True)

    def _mk_resp(status: int):
        r = MagicMock(spec=requests.Response)
        r.status_code = status
        if status >= 400:
            r.raise_for_status.side_effect = requests.HTTPError(f"{status} Server Error")
        else:
            r.raise_for_status.return_value = None
        return r

    # 1. 前两次 503，第三次 200 → 成功且 warning 出现 2 次，不泄露 query 敏感串
    sess_ok = MagicMock()
    sess_ok.request.side_effect = [_mk_resp(503), _mk_resp(503), _mk_resp(200)]
    caplog.clear()
    with (
        caplog.at_level(logging.WARNING, logger="app.extensions.adapters.base_adapter"),
        patch("app.extensions.adapters.base_adapter.time.sleep", return_value=None),
    ):
        resp = adapter._request_with_retry(
            "GET",
            "https://pan.example.com/api/list?secret_sig=SUPERSECRET",
            session=sess_ok,
        )
    assert resp.status_code == 200
    assert sess_ok.request.call_count == 3
    warns = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warns) == 2
    assert all("SUPERSECRET" not in w for w in warns)

    # 2. 三次 503 → 抛 HTTPError 且尝试 3 次
    sess_fail = MagicMock()
    sess_fail.request.side_effect = [_mk_resp(503), _mk_resp(503), _mk_resp(503)]
    with patch("app.extensions.adapters.base_adapter.time.sleep", return_value=None):
        try:
            adapter._request_with_retry("GET", "https://pan.example.com/api/list", session=sess_fail)
            assert False, "expected HTTPError"
        except requests.HTTPError:
            pass
    assert sess_fail.request.call_count == 3


# ---------------------------------------------------------------- R2-151 / R2-149 / R2-152


def test_r2_149_r2_151_adapter_capability_flags():
    assert QuarkAdapter.delete_semantics == "recycle"
    assert QuarkAdapter.supports_recycle is True
    assert UCAdapter.delete_semantics == "recycle"
    assert UCAdapter.supports_recycle is True
    assert Cloud115Adapter.delete_semantics == "recycle"
    assert Cloud115Adapter.supports_recycle is True
    assert Cloud189Adapter.delete_semantics == "permanent"
    assert Cloud189Adapter.supports_recycle is False
    assert BaiduAdapter.delete_semantics == "recycle"
    assert BaiduAdapter.supports_recycle is False


def test_r2_151_r2_152_cloud189_soft_delete_restore_purge_and_permanent_mode(tmp_path: Path):
    """覆盖 R2-151（永久删除文案）与 R2-152（软删除→隔离区→列表→还原→到期清理→夸克回归）。"""
    _engine, SessionLocal = _make_session(tmp_path)
    db = SessionLocal()
    try:
        acc189 = DriveAccount(name="电信网盘", drive_type="cloud189", cookie="ssoncookie=ok", enabled=True, runtime_status="active")
        acc_quark = DriveAccount(name="夸克主号", drive_type="quark", cookie="c=1", enabled=True, runtime_status="active")
        acc_baidu = DriveAccount(name="百度盘", drive_type="baidu", cookie="c=1", enabled=True, runtime_status="active")
        db.add_all([acc189, acc_quark, acc_baidu])
        db.commit()

        # 构造模拟天翼适配器（支持 move_files / mkdir / ls_dir / delete / rename）
        moved_calls: list[tuple[list[str], str]] = []
        deleted_calls: list[list[str]] = []
        renamed_calls: list[tuple[str, str]] = []
        dir_fids: dict[str, str] = {"/": "0", "/媒体库": "dir_media"}
        dir_contents: dict[str, list[dict]] = {"0": [{"fid": "dir_media", "file_name": "媒体库", "dir": True}]}

        class _Fake189:
            DRIVE_TYPE = "cloud189"
            delete_semantics = "permanent"
            supports_recycle = False
            supports_move = True
            is_active = True

            def get_fids(self, paths):
                out = []
                for p in paths:
                    if p == "/媒体库/_softdel_test":
                        out.append({"file_path": p, "fid": "fid_soft_001"})
                    elif p == "/媒体库/_perm_test":
                        out.append({"file_path": p, "fid": "fid_perm_002"})
                    elif p in dir_fids:
                        out.append({"file_path": p, "fid": dir_fids[p]})
                return out

            def ls_dir(self, pdir_fid):
                return {"code": 0, "data": {"list": list(dir_contents.get(str(pdir_fid), []))}}

            def mkdir(self, dir_path):
                fid = f"dir_{len(dir_fids) + 1}"
                dir_fids[dir_path] = fid
                dir_contents.setdefault(fid, [])
                return {"code": 0, "data": {"fid": fid}}

            def move_files(self, fids, to_pdir_fid):
                moved_calls.append((list(fids), str(to_pdir_fid)))
                return {"code": 0, "message": "ok"}

            def rename(self, fid, new_name):
                renamed_calls.append((str(fid), str(new_name)))
                return {"code": 0}

            def delete(self, fids):
                deleted_calls.append(list(fids))
                return {"code": 0, "message": "success"}

        fake189 = _Fake189()

        # 1. R2-152: 天翼默认走软删除，move 至 /_回收/<YYYY-MM-DD>/媒体库/_softdel_test
        res_soft = drive_trash.trash_drive_files(
            db,
            account_id=acc189.id,
            paths=["/媒体库/_softdel_test"],
            dry_run=False,
            confirm=True,
            deleted_by="admin",
            adapter_override=fake189,
        )
        assert res_soft["ok"] is True
        assert res_soft["soft_deleted"] is True
        assert res_soft["source"] == "soft_delete"
        assert res_soft["delete_semantics"] == "permanent"
        assert res_soft["dst_path"].startswith("/_回收/")
        assert res_soft["dst_path"].endswith("/_softdel_test")
        assert len(moved_calls) == 1
        assert moved_calls[0][0] == ["fid_soft_001"]
        assert len(deleted_calls) == 0

        # 2. R2-152: GET /trash 返回 source="soft_delete" 及 src_path/dst_path/deleted_at
        lst = drive_trash.list_drive_trash(db, account_id=acc189.id, adapter_override=fake189)
        assert lst["supported"] is True
        assert lst["source"] == "soft_delete"
        assert lst["delete_semantics"] == "permanent"
        assert len(lst["items"]) == 1
        item0 = lst["items"][0]
        assert item0["src_path"] == "/媒体库/_softdel_test"
        assert item0["dst_path"] == res_soft["dst_path"]
        assert item0["deleted_at"] is not None

        # 3. R2-152: POST /trash/restore 反向 move 回 /媒体库 且 restored_at 有值
        res_restore = drive_trash.restore_drive_trash(
            db,
            account_id=acc189.id,
            record_ids=[item0["record_id"]],
            adapter_override=fake189,
        )
        assert res_restore["ok"] is True
        assert res_restore["source"] == "soft_delete"
        assert res_restore["restored_count"] == 1
        row_after_restore = db.get(SoftDeleteItem, int(item0["record_id"]))
        assert row_after_restore is not None
        assert row_after_restore.restored_at is not None

        # 4. R2-152: 到期软删除清理调用原生 delete() 且写 purged_at
        expired_row = SoftDeleteItem(
            account_id=acc189.id,
            account_name=acc189.name,
            drive_type="cloud189",
            src_path="/媒体库/_expired_item",
            dst_path="/_回收/2026-01-01/媒体库/_expired_item",
            fid="fid_expired_999",
            size=1234,
            is_dir=False,
            deleted_at=datetime.now(timezone.utc) - timedelta(days=40),
            deleted_by="admin",
            purge_after=datetime.now(timezone.utc) - timedelta(days=1),
        )
        db.add(expired_row)
        db.commit()
        purge_res = drive_trash.purge_expired_soft_delete_items(
            db,
            account_id=acc189.id,
            trigger="manual",
            adapter_override=fake189,
        )
        assert purge_res["ok"] is True
        assert purge_res["purged"] == 1
        assert deleted_calls[-1] == ["fid_expired_999"]
        db.refresh(expired_row)
        assert expired_row.purged_at is not None

        # 5. R2-151: 显式 permanent=True 真删时，文案必须含「永久删除」且不含「移入回收站」
        res_perm = drive_trash.trash_drive_files(
            db,
            account_id=acc189.id,
            paths=["/媒体库/_perm_test"],
            dry_run=False,
            confirm=True,
            permanent=True,
            adapter_override=fake189,
        )
        assert res_perm["ok"] is True
        assert res_perm["soft_deleted"] is False
        assert res_perm["delete_semantics"] == "permanent"
        assert "永久删除" in res_perm["message"]
        assert "移入" not in res_perm["message"]

        # 6. R2-149: 百度（unknown + supports_recycle=False）GET /trash 返回 supported=False + 中文指引
        class _FakeBaidu:
            DRIVE_TYPE = "baidu"
            delete_semantics = "unknown"
            supports_recycle = False
            supports_move = False
            is_active = True

        lst_baidu = drive_trash.list_drive_trash(db, account_id=acc_baidu.id, adapter_override=_FakeBaidu())
        assert lst_baidu["supported"] is False
        assert lst_baidu["source"] == "unsupported"
        assert lst_baidu["delete_semantics"] == "unknown"
        assert "网盘 App" in lst_baidu["message"]

        # 7. R2-149 / R2-152 夸克回归：仍走原生回收站 source="native"
        class _FakeQuark:
            DRIVE_TYPE = "quark"
            delete_semantics = "recycle"
            supports_recycle = True
            supports_move = True
            is_active = True

            def delete(self, fids):
                return {"code": 0, "message": "ok"}

            def recycle_list(self, page=1, size=30):
                return [{"record_id": "rec_q1", "fid": "fq1", "file_name": "movie.mkv", "size": 500}]

        res_q = drive_trash.trash_drive_files(
            db,
            account_id=acc_quark.id,
            fids=["fq1"],
            dry_run=False,
            confirm=True,
            adapter_override=_FakeQuark(),
        )
        assert res_q["source"] == "native"
        assert res_q["soft_deleted"] is False
        assert res_q["delete_semantics"] == "recycle"
        assert "移入" in res_q["message"] and "回收站" in res_q["message"]
        lst_q = drive_trash.list_drive_trash(db, account_id=acc_quark.id, adapter_override=_FakeQuark())
        assert lst_q["supported"] is True
        assert lst_q["source"] == "native"
        assert len(lst_q["items"]) == 1
    finally:
        db.close()


def test_r2_152_alembic_single_head_and_reversible(tmp_path: Path):
    """R2-152: Alembic 单 head（v2.29.0+ 为 20260911_ai_agent），支持 upgrade -> downgrade -> upgrade 幂等。"""
    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    revs = {rev.revision for rev in script.walk_revisions("base", heads[0])}
    assert "20260909_soft_delete_items" in revs

    db_file = tmp_path / "alembic_v2250.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"

    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env, check=True)
    eng = create_engine(f"sqlite:///{db_file.as_posix()}")
    insp = inspect(eng)
    assert insp.has_table("soft_delete_items")
    idx_names = {idx["name"] for idx in insp.get_indexes("soft_delete_items")}
    assert "ix_soft_delete_account_purged" in idx_names
    assert "ix_soft_delete_drive_purge_after" in idx_names
    eng.dispose()

    subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "20260908_identify_cache"],
        cwd=str(backend_dir),
        env=env,
        check=True,
    )
    eng2 = create_engine(f"sqlite:///{db_file.as_posix()}")
    assert not inspect(eng2).has_table("soft_delete_items")
    eng2.dispose()

    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env, check=True)
    eng3 = create_engine(f"sqlite:///{db_file.as_posix()}")
    assert inspect(eng3).has_table("soft_delete_items")
    eng3.dispose()
