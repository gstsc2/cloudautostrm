"""v2.27.0：F-152 入库搬迁（预检/进度/取消/钩子）+ 同步任务账号解析与删除前取消。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.core.errors import ApiError
from app.services import library_migrate, sync_tasks


class FakeAdapter:
    def __init__(self, tree: dict[str, list[dict]]) -> None:
        self.tree = tree

    def ls_dir(self, path: str):
        return {"items": self.tree.get(path, [])}


class FakeSession:
    def __init__(self, row=None) -> None:
        self.row = row
        self.commits = 0

    def get(self, _model, _pk):
        return self.row

    def add(self, _obj):
        return None

    def commit(self):
        self.commits += 1

    def refresh(self, _obj):
        return None


def _patch_adapters(monkeypatch, src_tree, dst_tree):
    calls = {"n": 0}

    def fake_resolve(db, account_name="", *, prefer_drive_type=""):
        calls["n"] += 1
        return (FakeAdapter(src_tree), "夸克") if calls["n"] == 1 else (FakeAdapter(dst_tree), "电信网盘")

    monkeypatch.setattr(library_migrate, "resolve_write_adapter", fake_resolve)


def _tree():
    return {
        "/媒体库/剧": [
            {"file_name": "Season 01", "fid": "d1", "dir": True, "size": 0},
        ],
        "/媒体库/剧/Season 01": [
            {"file_name": "a.mkv", "fid": "f1", "dir": False, "size": 100},
            {"file_name": "b.mkv", "fid": "f2", "dir": False, "size": 200},
        ],
    }


# --- 预检：粒度与同账号拦截 ---

def test_preflight_rejects_episode_scope():
    with pytest.raises(ApiError) as exc:
        library_migrate.preflight(
            None,
            work_path="/媒体库/剧/Season 01/a.mkv",
            src_account_name="夸克",
            dst_account_name="电信网盘",
        )
    assert exc.value.code == "MIGRATE_UNSUPPORTED_SCOPE"


def test_preflight_rejects_same_account():
    with pytest.raises(ApiError) as exc:
        library_migrate.preflight(None, work_path="/媒体库/剧", src_account_name="夸克", dst_account_name="夸克")
    assert exc.value.code == "MIGRATE_SAME_ACCOUNT"


def test_preflight_counts_files_and_bytes(monkeypatch):
    _patch_adapters(monkeypatch, _tree(), {})
    out = library_migrate.preflight(None, work_path="/媒体库/剧", src_account_name="夸克", dst_account_name="电信网盘")
    assert out["src_files"] == 2
    assert out["src_bytes"] == 300
    assert out["dst_path"] == "/媒体库/剧"
    assert out["allowed"] is True
    assert out["sample"] == ["Season 01/a.mkv", "Season 01/b.mkv"]


def test_preflight_respects_max_files_limit(monkeypatch):
    _patch_adapters(monkeypatch, _tree(), {})
    monkeypatch.setattr(library_migrate.settings, "migrate_max_files", 1, raising=False)
    with pytest.raises(ApiError) as exc:
        library_migrate.preflight(None, work_path="/媒体库/剧", src_account_name="夸克", dst_account_name="电信网盘")
    assert exc.value.code == "MIGRATE_TOO_MANY_FILES"


def test_preflight_blocks_when_dst_exists_with_skip(monkeypatch):
    _patch_adapters(
        monkeypatch,
        _tree(),
        {
            "0": [{"file_name": "媒体库", "fid": "m1", "dir": True, "size": 0}],
            "m1": [{"file_name": "剧", "fid": "x", "dir": True, "size": 0}],
        },
    )
    out = library_migrate.preflight(None, work_path="/媒体库/剧", src_account_name="夸克", dst_account_name="电信网盘")
    assert out["dst_exists"] is True
    assert out["allowed"] is False


# --- 提交与进度 ---

def test_refresh_job_maps_success_and_runs_hooks_once(monkeypatch):
    row = SimpleNamespace(
        id=7,
        status="running",
        summary="",
        detail_json=json.dumps({"dl302_task_id": "t-1", "switch_strm": True, "hooks_done": False, "dst_account": "电信网盘"}),
        error_message=None,
        started_at=None,
        finished_at=None,
        duration_ms=0,
    )
    db = FakeSession(row)
    monkeypatch.setattr(
        library_migrate.dl302_grpc_client,
        "get_copy_task",
        lambda task_id: SimpleNamespace(status="success", total_items=2, done_items=2, failed_items=0, total_bytes=300, done_bytes=300, last_error=""),
    )
    hook_calls = {"n": 0}

    def fake_hooks(db_, *, job_id, detail):
        hook_calls["n"] += 1
        return {"ok": True}

    monkeypatch.setattr(library_migrate, "_run_hooks", fake_hooks)
    first = library_migrate.refresh_job(db, 7)
    assert first["status"] == "success"
    assert hook_calls["n"] == 1
    second = library_migrate.refresh_job(db, 7)
    assert second["status"] == "success"
    assert hook_calls["n"] == 1  # 已终态不再重复跑钩子


def test_refresh_job_marks_failed_when_items_fail(monkeypatch):
    row = SimpleNamespace(
        id=8,
        status="running",
        summary="",
        detail_json=json.dumps({"dl302_task_id": "t-2"}),
        error_message=None,
        started_at=None,
        finished_at=None,
        duration_ms=0,
    )
    db = FakeSession(row)
    monkeypatch.setattr(
        library_migrate.dl302_grpc_client,
        "get_copy_task",
        lambda task_id: SimpleNamespace(status="running", total_items=2, done_items=1, failed_items=1, total_bytes=300, done_bytes=100, last_error="上传失败"),
    )
    out = library_migrate.refresh_job(db, 8)
    assert out["status"] == "failed"
    assert row.error_message == "上传失败"


def test_rewrite_dl2_prefix_switches_dl_to_dl2(tmp_path, monkeypatch):
    strm_dir = tmp_path / "电视剧" / "韩剧" / "冬季 (2026)" / "Season 01"
    strm_dir.mkdir(parents=True)
    target = strm_dir / "冬季.S01E01.strm"
    target.write_text("http://host:5116/dl/189/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv\n", encoding="utf-8")
    other = strm_dir / "冬季.S01E02.strm"
    other.write_text("http://host:5116/dl/quark/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E02.mkv\n", encoding="utf-8")
    monkeypatch.setattr(library_migrate, "load_effective_strm_config", lambda db: {"strm_root_dir": str(tmp_path)})
    monkeypatch.setattr(library_migrate.settings, "dl2_enabled", True, raising=False)
    out = library_migrate._rewrite_dl2_prefix(None, rel_dir="/电视剧/韩剧/冬季 (2026)", drive_type="cloud189")
    assert out["changed"] == 1
    assert "/dl2/189/" in target.read_text(encoding="utf-8")
    assert "/dl/quark/" in other.read_text(encoding="utf-8")


def test_rewrite_dl2_prefix_skips_unsupported_drive(tmp_path):
    out = library_migrate._rewrite_dl2_prefix(None, rel_dir="/x", drive_type="quark")
    assert out["skipped"] is True


# --- 同步任务：account_name 解析与删除前取消 ---

class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _Scalars(self._rows)


class FakeExecSession:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.commits = 0

    def execute(self, _stmt):
        return _Result(self.rows)

    def commit(self):
        self.commits += 1

    def flush(self):
        return None


def test_resolve_account_id_by_name():
    db = FakeExecSession([SimpleNamespace(id=42, name="夸克")])
    assert sync_tasks._resolve_account_id(db, None, "夸克") == 42


def test_resolve_account_id_ambiguous():
    db = FakeExecSession([SimpleNamespace(id=1, name="夸克"), SimpleNamespace(id=2, name="夸克")])
    with pytest.raises(ApiError) as exc:
        sync_tasks._resolve_account_id(db, None, "夸克")
    assert exc.value.code == "SYNC_NETDISK_ACCOUNT_AMBIGUOUS"


def test_cancel_running_executions_calls_dl302(monkeypatch):
    execution = SimpleNamespace(
        status="running",
        stage="copy",
        message="",
        finished_at=None,
        stats_json=json.dumps({"dl302_task_id": "copy-9"}),
    )
    db = FakeExecSession([execution])
    cancelled = []
    monkeypatch.setattr(
        library_migrate.dl302_grpc_client,
        "cancel_copy_task",
        lambda task_id: cancelled.append(task_id),
    )
    import app.thirdparty.dl302_grpc_client as client_module

    monkeypatch.setattr(client_module, "cancel_copy_task", lambda task_id: cancelled.append(task_id))
    out = sync_tasks._cancel_running_executions(db, 1)
    assert out == ["copy-9"]
    assert execution.status == "cancelled"


def test_extract_items_understands_adapter_shapes():
    """quark 的 ls_dir 返回 {"data": {"list": [...]}}，别的适配器返回 {"items": [...]} 或裸列表。"""
    assert library_migrate._extract_items({"data": {"list": [{"fid": "1"}]}}) == [{"fid": "1"}]
    assert library_migrate._extract_items({"items": [{"fid": "2"}]}) == [{"fid": "2"}]
    assert library_migrate._extract_items([{"fid": "3"}]) == [{"fid": "3"}]
    assert library_migrate._extract_items({"data": {"file_list": [{"fid": "4"}]}}) == [{"fid": "4"}]
    assert library_migrate._extract_items({}) == []
    assert library_migrate._extract_items(None) == []
