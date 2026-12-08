"""v2.9.1 定向回归测试：R2-60（重整/回滚后 STRM 重建与缓存刷新）+ R2-59（残渣标题跳过 TMDB 语义）+ R2-28（画质/声道季目录剥离与乱序归并）。"""

from __future__ import annotations

from pathlib import Path
import inspect
from typing import Any

import pytest

from app.services import dl302_settings, dl302_strm
from app.services.library_repair import service as lr_service
from app.services.monitor_organize import identify


def test_r2_60_apply_and_rollback_rebuild_strm_with_valid_signature(fake_adapter, db_session, tmp_path: Path, monkeypatch) -> None:
    """R2-60: apply 与 rollback 调用 rebuild_dl302_strm(db, trigger=...)，不再传 full/prune_orphans，并返回 total_files。"""
    import json
    from app.models.drive_account import DriveAccount

    # 配置有效 STRM 前缀与临时目录，以及 1 个已配置扫描路径的启用账号，确保真实调用 rebuild_dl302_strm 走完整路径
    db_session.add(
        DriveAccount(
            name="r260-lib",
            drive_type="115",
            cookie="UID=1;CID=2;SEID=3",
            config_json=json.dumps({"strm_scan_path": "/媒体库"}, ensure_ascii=False),
            enabled=True,
            runtime_status="active",
        )
    )
    dl302_settings.update_dl302_setting(
        db_session,
        payload={
            "strm_enabled": True,
            "strm_mode": "auto",
            "strm_prefix_url": "http://127.0.0.1:5116",
        },
    )
    db_session.commit()
    real_load_cfg = dl302_strm.load_effective_strm_config
    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda db, mode=None: {**real_load_cfg(db, mode=mode), "strm_root_dir": str(tmp_path)},
    )

    called_triggers: list[str] = []
    real_rebuild = dl302_strm.rebuild_dl302_strm

    def _spy_rebuild(db, **kwargs):
        # 严格校验签名：传入任何非法参数都会立刻 TypeError
        inspect.signature(real_rebuild).bind(db, **kwargs)
        assert "full" not in kwargs
        assert "prune_orphans" not in kwargs
        called_triggers.append(str(kwargs.get("trigger") or ""))
        return real_rebuild(db, **kwargs)

    monkeypatch.setattr(dl302_strm, "rebuild_dl302_strm", _spy_rebuild)

    fake_adapter.add_file("/媒体库/电视剧/未分类/夜曲/Season 01/夜曲.S01E01.mkv", size=2048)
    fake_adapter.add_file("/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E02.mkv", size=2048)

    # 模拟 TMDB 返回 292741（夜曲 2026）
    monkeypatch.setattr(
        identify,
        "tmdb_search",
        lambda db, q, search_type="multi", year=None: (
            True,
            [{"id": 292741, "media_type": "tv", "name": "夜曲", "original_name": "Nocturne", "first_air_date": "2026-01-01"}],
            1,
            1,
            1,
        ),
    )
    monkeypatch.setattr(
        identify,
        "_fetch_details",
        lambda db, media_type, tmdb_id: {"name": "夜曲", "first_air_date": "2026-01-01", "genres": []},
    )

    preview = lr_service.preview_library_repair(
        db_session,
        root="/媒体库",
        scope="电视剧/未分类",
        adapter_override=fake_adapter,
        ai_enabled=False,
    )
    assert preview["ok"] is True
    assert preview["summary"]["merge"] >= 1

    applied = lr_service.apply_library_repair(
        db_session,
        plan_id=preview["plan_id"],
        refresh_strm=True,
        adapter_override=fake_adapter,
    )
    assert applied["ok"] is True
    assert applied["moved"] >= 1
    assert applied["strm"]["ok"] is True, applied["strm"]
    assert "total_files" in applied["strm"]
    assert applied["strm"]["total_files"] == applied["strm"]["generated_files"]
    assert called_triggers == ["library_repair"]

    # 回滚同样应成功重建 STRM 且 trigger 区分来源
    rolled = lr_service.rollback_library_repair(
        db_session,
        applied["batch_id"],
        refresh_strm=True,
        adapter_override=fake_adapter,
    )
    assert rolled["ok"] is True
    assert rolled["restored"] >= 1
    assert rolled["strm"]["ok"] is True, rolled["strm"]
    assert "total_files" in rolled["strm"]
    assert called_triggers == ["library_repair", "library_repair_rollback"]


def test_r2_60_refresh_cache_runs_before_rebuild_for_real_account(db_session, monkeypatch) -> None:
    """R2-60: 非 override 真实账号场景下，重整后必须先刷新目标账号 lsdir 缓存（trigger_strm=False），再 rebuild_dl302_strm。"""
    order: list[str] = []

    def _fake_refresh(account_id: int, **kwargs: Any):
        assert account_id == 7
        assert kwargs.get("savepath") == "/媒体库"
        assert kwargs.get("recursive_savepath") is True
        assert kwargs.get("trigger_strm") is False
        order.append("refresh_cache")
        return None

    def _fake_rebuild(db, *, trigger: str, **kwargs: Any):
        assert trigger == "library_repair"
        order.append("rebuild_strm")
        return {"ok": True, "generated_files": 56, "total_files": 56}

    import app.services.drive_account_lsdir_scan as scan_mod

    monkeypatch.setattr(scan_mod, "refresh_drive_account_lsdir_paths", _fake_refresh)
    monkeypatch.setattr(dl302_strm, "rebuild_dl302_strm", _fake_rebuild)

    res = lr_service._refresh_cache_and_rebuild_strm(
        db_session,
        account_id=7,
        root_norm="/媒体库",
        trigger="library_repair",
        adapter_override=None,
    )
    assert order == ["refresh_cache", "rebuild_strm"]
    assert res["ok"] is True
    assert res["total_files"] == 56
    assert res["cache_refreshed"] is True


def test_r2_59_residue_title_reports_invalid_not_unconfigured(db_session, monkeypatch) -> None:
    """R2-59: 残渣标题 `5 1` 跳过 TMDB 检索且不误报「TMDB 未配置」；真实未配置 TMDB 时正常标题仍报「TMDB 未配置」。"""
    # 场景 1：TMDB 已配置（正常返回），但标题是 `5 1` 残渣
    called_queries: list[str] = []

    def _configured_tmdb(db, q, search_type="multi", year=None):
        called_queries.append(q)
        return True, [], 1, 0, 0

    monkeypatch.setattr(identify, "tmdb_search", _configured_tmdb)

    res_residue = identify.identify_file(
        db_session,
        file_name="5 1.S01E06.mkv",
        parent_dir="电视剧/未分类/5 1/Season 01",
        directory_title=identify.work_title_from_parent("电视剧/未分类/5 1/Season 01"),
        path_hint="/媒体库/电视剧/未分类/5 1/Season 01/5 1.S01E06.mkv",
        use_tmdb=True,
        ai_enabled=False,
    )
    assert called_queries == []
    assert res_residue.needs_confirm is True
    assert "TMDB 未配置" not in res_residue.reason
    assert "标题无效" in res_residue.reason
    assert "5 1" in res_residue.reason
    assert "已跳过 TMDB 检索" in res_residue.reason

    # 场景 2：TMDB 真实未配置（api_key 为空 → tmdb_search 返回 ok=False），正常片名必须仍报「TMDB 未配置」
    monkeypatch.setattr(identify, "tmdb_search", lambda db, q, search_type="multi", year=None: (False, [], 1, 0, 0))
    res_unconf = identify.identify_file(
        db_session,
        file_name="夜曲.S01E01.mkv",
        parent_dir="电视剧/未分类/夜曲 (2026)/Season 01",
        directory_title=identify.work_title_from_parent("电视剧/未分类/夜曲 (2026)/Season 01"),
        path_hint="/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E01.mkv",
        use_tmdb=True,
        ai_enabled=False,
    )
    assert "TMDB 未配置" in res_unconf.reason
    assert "标题无效" not in res_unconf.reason


def test_r2_28_parent_tech_tag_stripping_and_order_independent_residue_merge(fake_adapter, db_session, monkeypatch) -> None:
    """R2-28: 带画质/音轨的季目录剥离干净不产生残渣；且即使 `5 1` 先于 `夜曲` 被扫描，也能归并进 `夜曲 (2026)`。"""
    # 1. 带画质/声道/装饰前缀的季目录清洗
    assert identify.work_title_from_parent("夜曲 (2026)/第 1 季 - 2160p WEB-DL HDR DV H265 DDP 5.1") == "夜曲"
    assert identify.work_title_from_parent("夜曲 (2026)/[4K] 第 1 季 - 2160p WEB-DL HDR DV H265 DDP 5.1 Atmos") == "夜曲"
    assert identify.work_title_from_parent("夜曲 (2026)/Season 01 - 1080p Blu-Ray DTS-HD MA 7.1") == "夜曲"
    assert identify.work_title_from_parent("电视剧/未分类/2160p WEB-DL HDR DV H265 DDP 5.1") == ""
    assert identify.work_title_from_parent("电视剧/未分类/Season 01 - 1080p Blu-Ray DTS-HD MA 7.1") == ""

    # 2. 复现 plan 219 扫描顺序：`5 1` 排在 `夜曲 (2026)` 之前
    fake_adapter.add_file("/媒体库/电视剧/未分类/5 1/Season 01/5 1.S01E06.mkv", size=2048)
    fake_adapter.add_file("/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E01.mkv", size=2048)
    fake_adapter.add_file("/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E02.mkv", size=2048)

    monkeypatch.setattr(
        identify,
        "tmdb_search",
        lambda db, q, search_type="multi", year=None: (
            True,
            [{"id": 292741, "media_type": "tv", "name": "夜曲", "original_name": "Nocturne", "first_air_date": "2026-01-01"}],
            1,
            1,
            1,
        ),
    )
    monkeypatch.setattr(
        identify,
        "_fetch_details",
        lambda db, media_type, tmdb_id: {"name": "夜曲", "first_air_date": "2026-01-01", "genres": []},
    )

    # 2a. 仅预览 `5 1` 子目录（无夜曲同行）→ needs_confirm，reason 为标题无效/残留，不含「TMDB 未配置」
    only_51 = lr_service.preview_library_repair(
        db_session,
        root="/媒体库",
        scope="电视剧/未分类/5 1",
        adapter_override=fake_adapter,
        ai_enabled=False,
    )
    assert only_51["summary"]["needs_confirm"] == 1
    only_item = only_51["items"][0]
    assert "TMDB 未配置" not in only_item["reason"]
    assert "标题无效" in only_item["reason"]

    # 2b. 预览整个 `电视剧/未分类` → `5 1.S01E06.mkv` 自动归并进 `夜曲 (2026)/Season 01/夜曲.S01E06.mkv`
    merged = lr_service.preview_library_repair(
        db_session,
        root="/媒体库",
        scope="电视剧/未分类",
        adapter_override=fake_adapter,
        ai_enabled=False,
    )
    by_src = {it["src_path"]: it for it in merged["items"]}
    e06 = by_src["/媒体库/电视剧/未分类/5 1/Season 01/5 1.S01E06.mkv"]
    assert e06["action"] == "merge", e06
    assert e06["dst_path"] == "/媒体库/电视剧/未分类/夜曲 (2026)/Season 01/夜曲.S01E06.mkv"
    assert e06["title"] == "夜曲"
    assert e06["tmdb_id"] == "292741"
