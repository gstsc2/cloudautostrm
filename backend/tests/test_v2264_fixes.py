"""v2.26.4：多根目录脏数据兼容（R2-158）+ 空根目录不阻塞 CAS + dl302 报错中文化（R2-159 一部分）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.errors import ApiError
from app.services import dl302_cas, dl302_settings


# --- R2-158：历史脏数据（Python 列表字面量字符串）要能被正确还原 ---

def test_normalize_account_posix_paths_parses_python_list_literal():
    raw = "['/媒体库', '/转存目录']"
    assert dl302_settings._normalize_account_posix_paths(raw) == ["/媒体库", "/转存目录"]


def test_normalize_account_posix_paths_parses_json_list_literal():
    raw = '["/媒体库", "/转存目录"]'
    assert dl302_settings._normalize_account_posix_paths(raw) == ["/媒体库", "/转存目录"]


def test_normalize_account_posix_paths_keeps_plain_string_behaviour():
    assert dl302_settings._normalize_account_posix_paths("/媒体库,/转存目录") == [
        "/媒体库",
        "/转存目录",
    ]
    assert dl302_settings._normalize_account_posix_paths(["/媒体库", "/转存目录/剧"]) == [
        "/媒体库",
        "/转存目录/剧",
    ]
    # 不是列表字面量的普通字符串（含 [ 但解析不出来）不抛错，按旧规则补前导斜杠
    assert dl302_settings._normalize_account_posix_paths("[/媒体库") == ["/[/媒体库"]


# --- 空根目录不阻塞 CAS 提交 ---

def _patch_stats(monkeypatch, mapping: dict[str, int]) -> None:
    from app.services import drive_account_lsdir_cache as cache_mod

    monkeypatch.setattr(
        cache_mod,
        "get_drive_account_lsdir_cache_subtree_stats",
        lambda db, *, account_id, full_path: {"file_total": mapping.get(full_path, 0)},
    )


def test_cas_ready_passes_when_one_root_has_files(monkeypatch):
    _patch_stats(monkeypatch, {"/媒体库": 64, "/转存目录": 0})
    queued: list[str] = []

    def fake_trigger(account_id, **kwargs):
        queued.append(kwargs.get("savepath", ""))
        return True

    monkeypatch.setattr(dl302_cas, "trigger_drive_account_lsdir_refresh_async", fake_trigger)
    account = SimpleNamespace(id=9)

    dl302_cas._ensure_media_lsdir_cache_ready(
        None, account, media_base_paths=["/媒体库", "/转存目录"], source="test"
    )

    # 不抛错，并且只对空根目录补了一次刷新
    assert queued == ["/转存目录"]


def test_cas_ready_still_raises_when_all_roots_empty(monkeypatch):
    _patch_stats(monkeypatch, {"/媒体库": 0, "/转存目录": 0})
    queued: list[str] = []

    def fake_trigger(account_id, **kwargs):
        queued.append(kwargs.get("savepath", ""))
        return True

    monkeypatch.setattr(dl302_cas, "trigger_drive_account_lsdir_refresh_async", fake_trigger)
    account = SimpleNamespace(id=9)

    with pytest.raises(ApiError) as excinfo:
        dl302_cas._ensure_media_lsdir_cache_ready(
            None, account, media_base_paths=["/媒体库", "/转存目录"], source="test"
        )

    assert excinfo.value.code == "DL302_CAS_LSDIR_CACHE_NOT_READY"
    assert "/媒体库" in excinfo.value.message and "/转存目录" in excinfo.value.message
    assert queued == ["/媒体库", "/转存目录"]


def test_cas_ready_tolerates_trigger_failure(monkeypatch):
    _patch_stats(monkeypatch, {"/媒体库": 66, "/转存目录": 0})

    def boom(account_id, **kwargs):
        raise RuntimeError("queue closed")

    monkeypatch.setattr(dl302_cas, "trigger_drive_account_lsdir_refresh_async", boom)
    account = SimpleNamespace(id=9)

    # 入队失败也不能影响提交（只记 warning）
    dl302_cas._ensure_media_lsdir_cache_ready(
        None, account, media_base_paths=["/媒体库", "/转存目录"], source="test"
    )


# --- R2-159：dl302 的 parse time 报错补中文说明 ---

def test_humanize_dl302_error_adds_hint_for_parse_time():
    text = dl302_cas._humanize_dl302_error("parse time: Nov 29, 2026, 1:36:52 AM")
    assert text.startswith("parse time: Nov 29, 2026, 1:36:52 AM")
    assert "同步根目录" in text


def test_humanize_dl302_error_keeps_other_text():
    assert dl302_cas._humanize_dl302_error("network unreachable") == "network unreachable"
    assert dl302_cas._humanize_dl302_error(None) == ""
