"""v2.41.1 回归测试：
1. 4 项审计/实测 Minor（custom_plugins urllib 收窄、cloud139_upload 脱敏与覆盖名、sync_executor size=0 洗码、error_catalog 提示）
2. 手动整理增强（文件夹递归展开、最小体积过滤、命名模板预设、综艺 date_seq 覆写、云盘/本地一键回滚与防重回滚）
3. MP v2 风格一键文件夹/文件手动刮削（本地视频直刮写 NFO）
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core import error_catalog
from app.core.errors import ApiError
from app.db.base import Base
from app.services import custom_plugins, manual_organize_ops, organize_records


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sess = SessionLocal()
    try:
        yield sess
    finally:
        sess.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 1. 4 项审计 Minor 回归
# ---------------------------------------------------------------------------
def test_custom_plugins_urllib_narrowed_to_parse_only():
    import ast

    # 放行 urllib.parse
    assert custom_plugins._scan_ast_security(ast.parse("import urllib.parse\nx = urllib.parse.quote('a b')\n")) == []
    assert custom_plugins._scan_ast_security(ast.parse("from urllib.parse import urlencode, urlparse\n")) == []
    assert custom_plugins._scan_ast_security(ast.parse("from urllib import parse\n")) == []

    # 拦截 urllib.request / 顶层 import urllib
    assert len(custom_plugins._scan_ast_security(ast.parse("import urllib.request\n"))) > 0
    assert len(custom_plugins._scan_ast_security(ast.parse("from urllib.request import urlopen\n"))) > 0
    assert len(custom_plugins._scan_ast_security(ast.parse("import urllib\n"))) > 0


def test_error_catalog_sync_backend_mentions_cloud139():
    info = error_catalog.lookup_error("SYNC_BACKEND_UNAVAILABLE")
    assert "cloud139" in info["hint"] or "移动云盘" in info["hint"]


def test_cloud139_upload_error_scrub_and_overwrite_return():
    from app.services import cloud139_upload

    class _FakeAdapter:
        def personal_kd_post(self, path: str, body: dict[str, Any], sign_catalog_id: str = "/") -> dict[str, Any]:
            if path == "/hcy/file/create":
                return {
                    "code": "9999",
                    "message": "failed Authorization: Bearer secret_tok_999888777",
                }
            return {}

    with pytest.raises(RuntimeError) as exc_info:
        cloud139_upload.upload_stream(
            _FakeAdapter(),
            parent_folder_id="0",
            file_name="demo.mp4",
            stream=iter([b"hello"]),
            file_size=5,
        )
    assert "secret_tok_999888777" not in str(exc_info.value)

    # 覆盖冲突清理返回 False 时保留实际改名后的 cloud_name
    class _FakeOverwriteAdapter:
        def personal_kd_post(self, path: str, body: dict[str, Any], sign_catalog_id: str = "/") -> dict[str, Any]:
            if path == "/hcy/file/create":
                return {
                    "success": True,
                    "data": {
                        "exist": True,
                        "fileId": "new-fid",
                        "fileName": "demo(1).mp4",
                    },
                }
            return {}

        def ls_dir(self, fid: str, max_items: int = 0):
            return []

    res = cloud139_upload.upload_stream(
        _FakeOverwriteAdapter(),
        parent_folder_id="0",
        file_name="demo.mp4",
        stream=iter([b"hello"]),
        file_size=5,
        overwrite=True,
    )
    assert res["rapid"] is True
    assert res["file_name"] == "demo(1).mp4"


# ---------------------------------------------------------------------------
# 2. 文件夹递归展开 + 模板预设 + 综艺 date_seq + 本地一键回滚
# ---------------------------------------------------------------------------
def test_manual_organize_folder_expand_templates_variety_and_rollback(db_session, tmp_path: Path, monkeypatch):
    # 允许临时目录通过本地路径校验
    monkeypatch.setattr(manual_organize_ops, "validate_local_organize_path", lambda p, field_name="": str(p))
    monkeypatch.setattr(organize_records, "validate_local_organize_path", lambda p, field_name="": str(p))

    src_dir = tmp_path / "source" / "现在就出发"
    src_dir.mkdir(parents=True)
    # 小文件 10 bytes + 两个足够大的视频文件（1.5 MiB）
    small_f = src_dir / "sample.mp4"
    small_f.write_bytes(b"0" * 100)
    f1 = src_dir / "2026-10-01 先导片上.mp4"
    f2 = src_dir / "2026-10-10 第1期上.mp4"
    f3 = src_dir / "2026-10-10 第1期下.mp4"
    for fp in (f1, f2, f3):
        fp.write_bytes(b"x" * (2 * 1024 * 1024))

    dst_root = tmp_path / "library" / "综艺"
    dst_root.mkdir(parents=True)

    # 1) 预览：传文件夹 + min_file_size_mb=1 + variety_mode=date_seq
    preview = organize_records.preview_manual_organize(
        db_session,
        {
            "storage_kind": "local",
            "action": "move",
            "target_root": str(dst_root),
            "media_type": "tv",
            "title": "现在就出发",
            "year": 2023,
            "season": 4,
            "variety_mode": "date_seq",
            "variety_extra_policy": "same_season",
            "min_file_size_mb": 1,
            "items": [{"path": str(src_dir), "name": "现在就出发", "is_dir": True}],
        },
    )
    assert preview["expanded_dir_count"] == 1
    assert preview["filtered_small_count"] == 1
    assert preview["total"] == 3
    assert preview["conflict_count"] == 0
    names = [it["target_name"] for it in preview["items"]]
    assert any("S04E01" in n for n in names)
    assert any("S04E02" in n for n in names)
    assert any("S04E03" in n for n in names)
    # 确认没有套娃目录
    for it in preview["items"]:
        assert "Season 04" in it["target_dir"]

    # 2) 执行本地移动
    apply_res = organize_records.apply_manual_organize(
        db_session,
        {
            "storage_kind": "local",
            "action": "move",
            "target_root": str(dst_root),
            "media_type": "tv",
            "title": "现在就出发",
            "year": 2023,
            "season": 4,
            "variety_mode": "date_seq",
            "variety_extra_policy": "same_season",
            "min_file_size_mb": 1,
            "scrape_nfo": False,
            "items": [{"path": str(src_dir), "name": "现在就出发", "is_dir": True}],
        },
        actor="tester",
        defer_media_sync=True,
    )
    db_session.commit()
    assert apply_res["ok"] is True
    assert apply_res["succeeded"] == 3
    batch_id = apply_res["batch_id"]
    assert isinstance(batch_id, int)
    assert not f1.exists() and not f2.exists() and not f3.exists()

    # 3) 查询批次历史并一键回滚
    batches_res = manual_organize_ops.list_organize_batches(db_session, limit=10)
    assert any(b["batch_id"] == batch_id and b["can_rollback"] is True and b["storage_kind"] == "local" for b in batches_res["items"])

    rb_res = manual_organize_ops.rollback_organize_batch(db_session, batch_id=batch_id, actor="tester", defer_media_sync=True)
    db_session.commit()
    assert rb_res["ok"] is True
    assert rb_res["restored"] == 3
    assert f1.exists() and f2.exists() and f3.exists()

    # 4) 防止重复回滚
    with pytest.raises(ApiError):
        manual_organize_ops.rollback_organize_batch(db_session, batch_id=batch_id, actor="tester", defer_media_sync=True)


def test_manual_organize_naming_presets(db_session, tmp_path: Path):
    f = tmp_path / "Dune.2021.2160p.WEB-DL.DV.HDR.H265.mkv"
    f.write_bytes(b"123")
    res_mv = organize_records.preview_manual_organize(
        db_session,
        {
            "storage_kind": "local",
            "action": "rename",
            "media_type": "movie",
            "title": "沙丘",
            "year": 2021,
            "naming_preset": "multi_version",
            "items": [{"path": str(f), "name": f.name, "is_dir": False}],
        },
    )
    target_name = res_mv["items"][0]["target_name"]
    assert "沙丘" in target_name
    assert "2160p" in target_name
    assert "H265" in target_name


# ---------------------------------------------------------------------------
# 3. MP v2 风格本地文件夹一键手动刮削
# ---------------------------------------------------------------------------
def test_manual_scrape_local_video_folder(db_session, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(manual_organize_ops, "validate_local_organize_path", lambda p, field_name="": str(p))

    show_dir = tmp_path / "订阅男友 (2026)" / "Season 01"
    show_dir.mkdir(parents=True)
    ep1 = show_dir / "订阅男友.S01E01.mp4"
    ep1.write_bytes(b"fake-video")

    monkeypatch.setattr(
        manual_organize_ops,
        "get_tmdb_detail_cached",
        lambda db, media_type, tmdb_id: (
            True,
            {
                "id": tmdb_id,
                "name": "订阅男友",
                "first_air_date": "2026-03-01",
                "overview": "测试剧情简介",
                "genres": [{"id": 18, "name": "剧情"}],
            },
            False,
            None,
            "hit",
        ),
    )

    res = manual_organize_ops.run_manual_scrape(
        db_session,
        storage_kind="local",
        paths=[str(show_dir)],
        is_dirs=[True],
        media_type="tv",
        tmdb_id=999001,
        title="订阅男友",
        year=2026,
        overwrite=True,
        download_images=False,
    )
    assert res["ok"] is True
    assert res["matched"] == 1
    assert res["scraped"] == 1
    assert (show_dir.parent / "tvshow.nfo").is_file()
    assert (show_dir / "订阅男友.S01E01.nfo").is_file()


def test_manual_organize_cloud_lsdir_cache_folder_expand(db_session):
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

    acc = DriveAccount(name="夸克测试", drive_type="quark", cookie="", config_json="{}", enabled=True)
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="root",
            fid="f-dune2",
            full_path="/转存目录/沙丘2/Dune.Part.Two.2024.UHD.BluRay.2160p.x265.DoVi.mkv",
            name="Dune.Part.Two.2024.UHD.BluRay.2160p.x265.DoVi.mkv",
            is_dir=False,
            size=20 * 1024 * 1024 * 1024,
        )
    )
    db_session.flush()

    res = organize_records.preview_manual_organize(
        db_session,
        {
            "storage_kind": "cloud",
            "account_id": acc.id,
            "account_name": acc.name,
            "action": "move",
            "target_root": "/影视/电影",
            "media_type": "movie",
            "title": "沙丘2",
            "year": 2024,
            "naming_preset": "multi_version",
            "items": [{"path": "/转存目录/沙丘2", "name": "沙丘2", "is_dir": True}],
        },
    )
    assert res["expanded_dir_count"] == 1
    assert res["total"] == 1
    assert "沙丘2" in res["items"][0]["target_name"]
    assert "2160p" in res["items"][0]["target_name"]
    assert res.get("warnings") == []

    # 云盘整理填写 Windows 本地盘符路径直接拦截
    with pytest.raises(ApiError):
        organize_records.preview_manual_organize(
            db_session,
            {
                "storage_kind": "cloud",
                "account_id": acc.id,
                "action": "move",
                "target_root": r"C:\media\movies",
                "items": [{"path": "/转存目录/沙丘2/Dune.Part.Two.2024.mkv", "name": "Dune.Part.Two.2024.mkv"}],
            },
        )

    # 云盘整理填写宿主机 /vol3/... 疑似本地路径返回显式警告
    warn_res = organize_records.preview_manual_organize(
        db_session,
        {
            "storage_kind": "cloud",
            "account_id": acc.id,
            "action": "move",
            "target_root": "/vol1/1000/media",
            "items": [{"path": "/转存目录/沙丘2/Dune.Part.Two.2024.mkv", "name": "Dune.Part.Two.2024.mkv"}],
        },
    )
    assert len(warn_res.get("warnings") or []) == 1
