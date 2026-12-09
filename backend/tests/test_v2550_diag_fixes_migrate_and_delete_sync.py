"""v2.55.0 综合回归测试：
1. 诊断包 5 项 MySQL/PB 级大库根因修复 + 伴随镜像缓存 403 强刷重试；
2. 跨平台 STRM + 本地元数据迁移全闭环（缺 NFO 自动排队 TMDB 补全 + Fail-Closed 孤儿 .strm/空目录备份清理）；
3. 全网盘站内删除 0 秒 O(1) 清理 .strm/伴随/单版本空目录 + StrmScrapeItem 增量裁剪 + 删源即时联动状态与一键开启接口。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from types import SimpleNamespace
import zipfile

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.router import api_router
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.core.settings import settings
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.models.strm_scrape import StrmScrapeItem
from app.services import drive_account_lsdir_cache as lsdir_cache_svc
from app.services import drive_account_lsdir_scan as lsdir_scan_svc
from app.services import library_episode_dedup
from app.services.dl302_settings import (
    get_or_create_dl302_setting,
    parse_dl302_config_kv,
    serialize_dl302_config_kv,
    update_dl302_setting,
)
from app.services.dl302_strm_parts import audit as strm_audit
from app.services.dl302_strm_parts import delete_sync as strm_delete_sync
from app.services.dl302_strm_parts import incremental_ops as strm_incremental_ops
from app.services.dl302_strm_parts import platform_migrate
from app.services.dl302_strm_parts import preview as strm_preview
from app.services.dl302_strm_parts import sidecar_mirror
from app.services.strm_scrape import scraper as strm_scraper


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, SessionCls


def _build_client(SessionCls):
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        s = SessionCls()
        try:
            yield s
        finally:
            s.close()

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="admin", is_active=True),
            roles=["admin"],
            permissions={p[0] for p in PERMISSIONS_SEED},
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


def _set_test_strm_root(db, strm_root: Path, **kv_extra: str) -> None:
    st = get_or_create_dl302_setting(db)
    kv = parse_dl302_config_kv(st.config_kv)
    kv["StrmEnabled"] = "true"
    kv["StrmMode"] = "independent"
    kv["StrmLayout"] = "account"
    kv["StrmRootDir"] = str(strm_root)
    for k, v in kv_extra.items():
        kv[k] = v
    st.config_kv = serialize_dl302_config_kv(kv)
    db.flush()


# ---------------------------------------------------------------------------
# Pillar 0: 诊断包 5 项 MySQL/PB 级大库根因修复 + 伴随 403 强刷重试
# ---------------------------------------------------------------------------


def test_v2550_mysql_ci_upsert_dedup_and_existing_reuse(monkeypatch):
    """MySQL utf8mb4_0900_ai_ci 下同批/存量大小写及尾空格冲突应平滑归一复用，不触发 1062 IntegrityError。"""
    _eng, SessionCls = _make_memory_session()
    monkeypatch.setattr(lsdir_cache_svc, "_is_ci_unique_dialect", lambda _db: True)

    with SessionCls() as db:
        acc = DriveAccount(
            name="115-mysql-ci",
            drive_type="115",
            cookie="UID=1",
            config_json="{}",
            enabled=True,
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)

        # 1) 同批内大小写 + 尾空格冲突：Logo.png / logo.png / Logo.png 应合并为 1 条
        written = lsdir_cache_svc.upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="pf_show_a",
            parent_path="/Emby/ShowA",
            items=[
                {"fid": "f1", "name": "Logo.png", "is_dir": False, "size": 100},
                {"fid": "f2", "name": "logo.png", "is_dir": False, "size": 200},
                {"fid": "f3", "name": "Logo.png ", "is_dir": False, "size": 300},
            ],
            prune_missing=True,
        )
        db.commit()
        rows = db.scalars(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc.id)).all()
        assert len(written) == 1
        assert len(rows) == 1
        assert rows[0].size == 300

        # 2) 二次扫描仅改大小写（LOGO.PNG）且换了 fid，应复用既有行而非 INSERT 撞唯一键
        written2 = lsdir_cache_svc.upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="pf_show_a",
            parent_path="/Emby/ShowA",
            items=[
                {"fid": "f4", "name": "LOGO.PNG", "is_dir": False, "size": 450},
            ],
            prune_missing=True,
        )
        db.commit()
        rows2 = db.scalars(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc.id)).all()
        assert len(written2) == 1
        assert len(rows2) == 1
        assert rows2[0].fid == "f4"
        assert rows2[0].size == 450


def test_v2550_persist_backoff_fast_fails_integrity_error():
    """确定性 IntegrityError (1062) 必须立刻抛出 _LocalDbPersistError，禁止无意义退避重试 4 次白睡 32s。"""
    calls = 0

    def _boom():
        nonlocal calls
        calls += 1
        raise IntegrityError("INSERT ...", {}, Exception("1062 Duplicate entry"))

    with pytest.raises(lsdir_scan_svc._LocalDbPersistError):
        lsdir_scan_svc._persist_with_local_db_backoff(_boom, is_paused=lambda: False, delays=(2.0, 5.0, 10.0))
    assert calls == 1


def test_v2550_streaming_audit_early_stops_without_full_rglob(tmp_path: Path, monkeypatch):
    """流式 os.scandir 前缀审计应按序早停、忽略 .trash/隐藏文件，不依赖 sorted(rglob)。"""
    strm_root = tmp_path / "strm"
    for i in range(4):
        d = strm_root / f"Dir{i:02d}"
        d.mkdir(parents=True, exist_ok=True)
        for j in range(3):
            (d / f"Movie_{j}.strm").write_text(f"http://192.168.1.2:5116/dl2/115/Dir{i:02d}/Movie_{j}.mkv\n", encoding="utf-8")
    trash_dir = strm_root / ".trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    (trash_dir / "ignored.strm").write_text("http://bad/x\n", encoding="utf-8")
    (strm_root / ".hidden.strm").write_text("http://bad/h\n", encoding="utf-8")

    # 直接迭代应恰好产出 12 条（忽略 .trash 与隐藏文件）
    all_found = list(strm_audit.iter_safe_strm_files(strm_root))
    assert len(all_found) == 12
    assert all(not rel.startswith(".") for _, rel in all_found)

    # 通过 audit_strm_prefixes_cached(max_files=3) 验证早停
    _eng, SessionCls = _make_memory_session()
    with SessionCls() as db:
        _set_test_strm_root(db, strm_root, StrmPrefixURL="http://192.168.1.2:5116")
        db.commit()

    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)
    monkeypatch.setattr("app.core.net_safety.validate_strm_root_path", lambda p: str(p))
    strm_audit.invalidate_strm_prefix_audit_cache()
    res = strm_audit.audit_strm_prefixes_cached(force=True, max_files=3)
    assert res["total_files"] == 3
    assert res["truncated"] is True
    assert res["mismatch"] is False
    assert res["entries"][0]["count"] == 3


def test_v2550_preview_count_cache_reuses_snapshot_while_refreshing(monkeypatch):
    """扫盘期 cache_total/last_scanned 持续跳动时应复用最近快照而非 100% 穿透全表游标扫描。"""
    _eng, SessionCls = _make_memory_session()
    strm_preview._invalidate_account_media_count_cache()

    with SessionCls() as db:
        acc = DriveAccount(name="115-big", drive_type="115", cookie="UID=1", config_json="{}", enabled=True)
        db.add(acc)
        db.flush()
        db.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="115",
                    parent_fid="pf0",
                    fid="f1",
                    name="A.mkv",
                    full_path="/Movies/A.mkv",
                    is_dir=False,
                    size=1024,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="115",
                    parent_fid="pf0",
                    fid="f2",
                    name="poster.jpg",
                    full_path="/Movies/poster.jpg",
                    is_dir=False,
                    size=128,
                ),
            ]
        )
        db.commit()

        src = SimpleNamespace(scan_base_path="/Movies", allowed_exts=frozenset({".mkv", ".mp4"}))
        # 1) 稳态首次计算：精确识别 1 个视频
        c1 = strm_preview._count_account_cached_media_fast(
            db,
            account_id=acc.id,
            sources=[src],
            cache_total=2,
            last_scanned=datetime(2026, 12, 7, 1, 0, 0, tzinfo=timezone.utc),
            is_refreshing=False,
        )
        assert c1 == 1

        # 2) 扫盘进行中，即使 cache_total 与 last_scanned 剧烈变化，也直接复用快照 1（不穿透 db.execute）
        orig_execute = db.execute

        def _forbid_scan(*a, **kw):
            raise AssertionError("扫盘期间已有近期快照，不应穿透执行全表扫描")

        monkeypatch.setattr(db, "execute", _forbid_scan)
        c2 = strm_preview._count_account_cached_media_fast(
            db,
            account_id=acc.id,
            sources=[src],
            cache_total=999999,
            last_scanned=datetime(2026, 12, 7, 1, 2, 0, tzinfo=timezone.utc),
            is_refreshing=True,
        )
        assert c2 == 1

        # 3) 冷启动 + 扫盘进行中无快照时走轻量 SQL 索引计数兜底
        monkeypatch.setattr(db, "execute", orig_execute)
        strm_preview._invalidate_account_media_count_cache()
        c3 = strm_preview._count_account_cached_media_fast(
            db,
            account_id=acc.id,
            sources=[src],
            cache_total=2,
            last_scanned=datetime(2026, 12, 7, 1, 3, 0, tzinfo=timezone.utc),
            is_refreshing=True,
        )
        assert c3 == 2  # SQL 索引计数统计 /Movies 下的非目录文件数，零游标遍历


def test_v2550_strm_scrape_sql_aggregation_list_items_and_dirs():
    """strm_scrape.list_items() 与 list_dirs() 通过 SQL 聚合精确返回全库计数与顶层目录统计。"""
    _eng, SessionCls = _make_memory_session()
    with SessionCls() as db:
        db.add_all(
            [
                StrmScrapeItem(rel_path="Movies/A/A.strm", file_name="A.strm", dir_rel="Movies/A", status="scraped", has_nfo=True, locked=True),
                StrmScrapeItem(rel_path="Movies/B/B.strm", file_name="B.strm", dir_rel="Movies/B", status="pending", has_nfo=False, locked=False),
                StrmScrapeItem(rel_path="TV/Show/S01E01.strm", file_name="S01E01.strm", dir_rel="TV/Show", status="failed", has_nfo=False, locked=False),
                StrmScrapeItem(rel_path="TV/Show/S01E02.strm", file_name="S01E02.strm", dir_rel="TV/Show", status="doubt", has_nfo=False, locked=False),
            ]
        )
        db.commit()

        res = strm_scraper.list_items(db, page=1, page_size=2)
        assert res["total"] == 4
        assert len(res["items"]) == 2
        assert res["summary"] == {
            "total": 4,
            "scraped": 1,
            "pending": 1,
            "failed": 1,
            "doubt": 1,
            "missing_nfo": 3,
            "locked": 1,
            "ai_fallback": 0,
        }

        dirs = strm_scraper.list_dirs(db)
        by_dir = {d["dir"]: d for d in dirs}
        assert by_dir["Movies"] == {"dir": "Movies", "label": "Movies", "total": 2, "missing_nfo": 1, "failed": 0}
        assert by_dir["TV"] == {"dir": "TV", "label": "TV", "total": 2, "missing_nfo": 2, "failed": 1}


def test_v2550_library_episode_dedup_no_period_attr_error_and_sidecar_403_retry(tmp_path: Path, monkeypatch):
    """library_episode_dedup 不再访问不存在的 parsed.period；sidecar_mirror 缓存命中 403 时强刷重取直链重试 1 次。"""
    # 1) library_episode_dedup
    sig = library_episode_dedup.extract_episode_signature("随机未命名综艺第20260501期.mkv", full_path="/Variety/随机未命名综艺第20260501期.mkv")
    assert isinstance(sig, dict)
    assert "keys" in sig

    sig2 = library_episode_dedup.extract_episode_signature("普通无期数电影.mkv", full_path="/Movies/普通无期数电影.mkv")
    assert isinstance(sig2, dict)

    # 2) sidecar_mirror 缓存命中 403 自动强刷重试
    target = tmp_path / "out" / "tvshow.nfo"
    resolve_calls: list[bool] = []
    dl_calls: list[str] = []

    def _fake_resolve(_db, _drive_key, _path, **kwargs):
        nocache = bool(kwargs.get("nocache"))
        resolve_calls.append(nocache)
        if not nocache:
            return SimpleNamespace(url="https://cdn.example/stale.nfo", upstream_headers=()), "hit", 1.0, 0.0
        return SimpleNamespace(url="https://cdn.example/fresh.nfo", upstream_headers=()), "miss", 1.0, 0.0

    def _fake_stream(url, *, headers, tmp_path: Path, max_bytes, session=None, use_proxy=False):
        dl_calls.append(url)
        if "stale" in url:
            raise RuntimeError("上游返回 HTTP 403")
        tmp_path.write_bytes(b"<tvshow/>")
        return 9

    monkeypatch.setattr("app.services.dl2_redirect.resolve_for_redirect", _fake_resolve)
    monkeypatch.setattr(sidecar_mirror, "_stream_download_with_safe_redirects", _fake_stream)

    _eng, SessionCls = _make_memory_session()
    with SessionCls() as db:
        written = sidecar_mirror._default_download_sidecar(
            db,
            drive_key="115",
            url_path="/Movies/tvshow.nfo",
            fid="f99",
            pick_code="pc99",
            target_path=target,
            max_bytes=1024 * 1024,
            account_id=1,
        )
    assert written == 9
    assert resolve_calls == [False, True]
    assert dl_calls == ["https://cdn.example/stale.nfo", "https://cdn.example/fresh.nfo"]
    assert target.read_bytes() == b"<tvshow/>"


# ---------------------------------------------------------------------------
# Pillar 1: 跨平台 STRM + 元数据迁移闭环（缺 NFO 自动排队 TMDB + 安全孤儿清理）
# ---------------------------------------------------------------------------


def test_v2550_platform_migrate_missing_nfo_backfill_and_orphan_prune(tmp_path: Path, monkeypatch):
    """验证模式 1 与模式 2：Fail-Closed 完整缓存护栏、孤儿备份清理+多版本目录保护、缺 NFO 自动排队 TMDB 补全。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    data_dir = tmp_path / "app_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))
    allowed = tmp_path / "allowed"
    allowed.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(allowed))

    _eng, SessionCls = _make_memory_session()
    monkeypatch.setattr(platform_migrate, "SessionLocal", SessionCls)
    with platform_migrate._MIGRATE_JOBS_LOCK:
        platform_migrate._MIGRATE_JOBS.clear()
        platform_migrate._MIGRATE_CANCEL_EVENTS.clear()

    strm_root = allowed / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)

    # 创建 4 类作品目录：
    # A. 正常存在且已有 NFO
    dir_a = strm_root / "115" / "Movies" / "ExistMovie (2024)"
    dir_a.mkdir(parents=True, exist_ok=True)
    (dir_a / "ExistMovie.strm").write_text("http://old-platform:8095/d/115/Movies/ExistMovie (2024)/ExistMovie.mkv\n", encoding="utf-8")
    (dir_a / "ExistMovie.nfo").write_text("<movie><title>Exist</title></movie>", encoding="utf-8")

    # B. 正常存在但缺 NFO
    dir_b = strm_root / "115" / "Movies" / "NoNfoMovie (2025)"
    dir_b.mkdir(parents=True, exist_ok=True)
    (dir_b / "NoNfoMovie.strm").write_text("http://old-platform:8095/d/115/Movies/NoNfoMovie (2025)/NoNfoMovie.mkv\n", encoding="utf-8")

    # C. 网盘已删单版本孤儿作品（.strm + .nfo + poster.jpg → 整目录清空）
    dir_c = strm_root / "115" / "Movies" / "GhostSingle (2023)"
    dir_c.mkdir(parents=True, exist_ok=True)
    (dir_c / "GhostSingle.strm").write_text("http://old-platform:8095/d/115/Movies/GhostSingle (2023)/GhostSingle.mkv\n", encoding="utf-8")
    (dir_c / "GhostSingle.nfo").write_text("<movie><title>Ghost</title></movie>", encoding="utf-8")
    (dir_c / "poster.jpg").write_bytes(b"JPG")

    # D. 多版本目录：4K 存在、1080p 失联 → 只删 1080p，保留 4K 和共享 poster.jpg 与目录
    dir_d = strm_root / "115" / "Movies" / "MultiVer (2024)"
    dir_d.mkdir(parents=True, exist_ok=True)
    (dir_d / "MultiVer.4K.strm").write_text("http://old-platform:8095/d/115/Movies/MultiVer (2024)/MultiVer.4K.mkv\n", encoding="utf-8")
    (dir_d / "MultiVer.1080p.strm").write_text("http://old-platform:8095/d/115/Movies/MultiVer (2024)/MultiVer.1080p.mkv\n", encoding="utf-8")
    (dir_d / "MultiVer.nfo").write_text("<movie><title>Multi</title></movie>", encoding="utf-8")
    (dir_d / "poster.jpg").write_bytes(b"JPG-MULTI")

    with SessionCls() as db:
        _set_test_strm_root(
            db,
            strm_root,
            StrmPrefixURL="http://192.168.9.117:5116",
            StrmEmbedFidAnchor="true",
        )
        acc = DriveAccount(
            name="115",
            drive_type="115",
            cookie="UID=1;CID=2;SEID=3",
            config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "strm_scan_path": "/Emby"}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc)
        db.flush()
        db.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="pfa", fid="fa1", pick_code="pca1",
                    name="ExistMovie.mkv",
                    full_path="/Emby/Movies/ExistMovie (2024)/ExistMovie.mkv", is_dir=False, size=1000,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="pfb", fid="fb1", pick_code="pcb1",
                    name="NoNfoMovie.mkv",
                    full_path="/Emby/Movies/NoNfoMovie (2025)/NoNfoMovie.mkv", is_dir=False, size=1000,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="pfd", fid="fd4k", pick_code="pcd4k",
                    name="MultiVer.4K.mkv",
                    full_path="/Emby/Movies/MultiVer (2024)/MultiVer.4K.mkv", is_dir=False, size=2000,
                ),
            ]
        )
        db.commit()
        acc_id = acc.id

    # A) Fail-Closed 护栏测试：账号扫盘中时禁止孤儿清理
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_refresh_status.list_statuses",
        lambda _ids=None: [{"account_id": acc_id, "status": "running"}],
    )
    with SessionCls() as db:
        prev_blocked = platform_migrate.preview_platform_strm_migration(
            db,
            mode="rewrite_strm",
            target_dir=str(strm_root),
            auto_queue_missing_nfo=True,
            prune_orphan_strm=True,
        )
    assert prev_blocked["orphan_prune_allowed"] is False
    assert prev_blocked["counts"]["orphan_strm_count"] == 0

    # B) 缓存完备且空闲时：预览精确计数
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_refresh_status.list_statuses",
        lambda _ids=None: [],
    )
    monkeypatch.setattr(platform_migrate, "_is_tmdb_configured_for_backfill", lambda _db: True)
    queued_calls: list[dict] = []

    def _fake_submit_scrape(**kwargs):
        queued_calls.append(dict(kwargs))
        return {"ok": True, "job_id": "nfo-job-2550", "message": "已入队"}

    monkeypatch.setattr("app.services.strm_scrape.scraper.submit_scrape_job", _fake_submit_scrape)

    with SessionCls() as db:
        prev = platform_migrate.preview_platform_strm_migration(
            db,
            mode="rewrite_strm",
            target_dir=str(strm_root),
            auto_queue_missing_nfo=True,
            prune_orphan_strm=True,
        )
    assert prev["orphan_prune_allowed"] is True
    assert prev["counts"]["will_rewrite"] == 3
    assert prev["counts"]["orphan_strm_count"] == 2
    assert prev["counts"]["orphan_empty_dirs_count"] == 1
    assert prev["counts"]["missing_nfo_dirs"] == 1

    # C) 直接同步执行模式 1 任务：改写 3 个 + 备份清理 2 个孤儿（清掉 GhostSingle 空目录，保留 MultiVer 4K 与海报）+ 排队 TMDB 补全
    job_id = "test_v2550_rewrite_1"
    cancel_ev1 = platform_migrate.threading.Event()
    with platform_migrate._MIGRATE_JOBS_LOCK:
        platform_migrate._MIGRATE_JOBS[job_id] = {"job_id": job_id, "mode": "rewrite_strm", "status": "running", "finished": False}
        platform_migrate._MIGRATE_CANCEL_EVENTS[job_id] = cancel_ev1

    res = platform_migrate._execute_rewrite_strm_job(
        job_id,
        {
            "target_dir": str(strm_root),
            "prefix_url": "http://192.168.9.117:5116",
            "account_ids": [acc_id],
            "backup": True,
            "auto_queue_missing_nfo": True,
            "prune_orphan_strm": True,
        },
        cancel_ev1,
        SimpleNamespace(cancelled=False, update=lambda *a, **kw: None),
    )
    assert res["rewritten"] == 3
    assert res["pruned_orphans"] == 2
    assert res["missing_nfo_dirs"] == 1
    assert res["tmdb_backfill_queued"] is True
    assert len(queued_calls) == 1
    assert queued_calls[0]["mode"] == "missing_only"
    assert queued_calls[0]["auto_refresh_index"] is True

    # 校验磁盘状态
    assert (dir_a / "ExistMovie.strm").exists()
    assert "/dl2/115/" in (dir_a / "ExistMovie.strm").read_text(encoding="utf-8")
    assert (dir_a / "ExistMovie.nfo").exists()
    assert not dir_c.exists(), "单版本孤儿作品目录应连同残余伴随一并删除"
    assert not (dir_d / "MultiVer.1080p.strm").exists()
    assert (dir_d / "MultiVer.4K.strm").exists(), "多版本目录其他版本必须保留"
    assert (dir_d / "poster.jpg").exists(), "多版本目录共享海报必须保留"

    # 校验 ZIP 备份包含被清理的孤儿 .strm（可一键回滚）
    bname = res["backup_filename"]
    assert bname
    zpath = data_dir / "backups" / bname
    assert zpath.is_file()
    with zipfile.ZipFile(zpath, "r") as zf:
        names = set(zf.namelist())
    assert any(n.endswith("GhostSingle.strm") for n in names)
    assert any(n.endswith("MultiVer.1080p.strm") for n in names)

    # D) 模式 2：从只读旧源目录导入缺失 NFO，验证源目录零改动且已存在 NFO 自动跳过
    old_src = allowed / "old_src"
    (old_src / "115" / "Movies" / "NoNfoMovie (2025)").mkdir(parents=True, exist_ok=True)
    (old_src / "115" / "Movies" / "NoNfoMovie (2025)" / "NoNfoMovie.nfo").write_text("<movie><title>Imported</title></movie>", encoding="utf-8")
    (old_src / "115" / "Movies" / "NoNfoMovie (2025)" / "NoNfoMovie.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
    (old_src / "115" / "Movies" / "ExistMovie (2024)").mkdir(parents=True, exist_ok=True)
    (old_src / "115" / "Movies" / "ExistMovie (2024)" / "ExistMovie.nfo").write_text("<movie><title>SHOULD_SKIP</title></movie>", encoding="utf-8")

    job_id2 = "test_v2550_import_1"
    cancel_ev2 = platform_migrate.threading.Event()
    with platform_migrate._MIGRATE_JOBS_LOCK:
        platform_migrate._MIGRATE_JOBS[job_id2] = {"job_id": job_id2, "mode": "import_metadata", "status": "running", "finished": False}
        platform_migrate._MIGRATE_CANCEL_EVENTS[job_id2] = cancel_ev2

    queued_calls.clear()
    res2 = platform_migrate._execute_import_metadata_job(
        job_id2,
        {
            "source_dir": str(old_src),
            "target_dir": str(strm_root),
            "only_matched_strm_dirs": True,
            "overwrite_existing": False,
            "transfer_mode": "copy",
            "auto_queue_missing_nfo": True,
            "prune_orphan_strm": False,
        },
        cancel_ev2,
        SimpleNamespace(cancelled=False, update=lambda *a, **kw: None),
    )
    assert res2["copied"] == 2
    assert (dir_b / "NoNfoMovie.nfo").exists()
    assert (dir_b / "NoNfoMovie.srt").exists()
    assert "Exist" in (dir_a / "ExistMovie.nfo").read_text(encoding="utf-8")  # 同名跳过保护
    assert (old_src / "115" / "Movies" / "NoNfoMovie (2025)" / "NoNfoMovie.nfo").exists()  # 源目录零修改
    # 导入后所有目录都有 NFO，不应再排队 TMDB
    assert res2["missing_nfo_dirs"] == 0
    assert res2["tmdb_backfill_queued"] is False
    assert queued_calls == []


# ---------------------------------------------------------------------------
# Pillar 2: 站内删源 0 秒 O(1) 清理 + StrmScrapeItem 增量裁剪 + 状态与一键开启接口
# ---------------------------------------------------------------------------


def test_v2550_instant_cloud_delete_sync_single_and_multi_version_and_scrape_prune(tmp_path: Path, monkeypatch):
    """站内删源直推应 O(1) 删 .strm/伴随/单版本空目录、保护多版本目录、并 O(Δ) 清理 StrmScrapeItem。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    strm_root = tmp_path / "strm_del"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(strm_incremental_ops, "validate_strm_root_path", lambda p: str(p))

    _eng, SessionCls = _make_memory_session()
    with SessionCls() as db:
        _set_test_strm_root(
            db,
            strm_root,
            StrmPrefixURL="http://127.0.0.1:5116",
            StrmAutoRefreshMedia="false",
        )
        acc = DriveAccount(
            name="quark1",
            drive_type="quark",
            cookie="k=v",
            config_json=json.dumps({"cookie": "k=v", "strm_scan_path": "/Media"}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc)
        db.flush()

        # 单版本作品 Solo
        solo_dir = strm_root / "quark1" / "Movies" / "Solo (2024)"
        solo_dir.mkdir(parents=True, exist_ok=True)
        (solo_dir / "Solo.strm").write_text("http://127.0.0.1:5116/dl2/quark/Movies/Solo (2024)/Solo.mkv\n", encoding="utf-8")
        (solo_dir / "Solo.nfo").write_text("<movie/>", encoding="utf-8")
        (solo_dir / "Solo.ass").write_text("[Script Info]", encoding="utf-8")
        (solo_dir / "poster.jpg").write_bytes(b"JPG")

        # 多版本作品 Dual
        dual_dir = strm_root / "quark1" / "Movies" / "Dual (2024)"
        dual_dir.mkdir(parents=True, exist_ok=True)
        (dual_dir / "Dual.1080p.strm").write_text("http://127.0.0.1:5116/dl2/quark/Movies/Dual (2024)/Dual.1080p.mkv\n", encoding="utf-8")
        (dual_dir / "Dual.1080p.nfo").write_text("<movie/>", encoding="utf-8")
        (dual_dir / "Dual.4K.strm").write_text("http://127.0.0.1:5116/dl2/quark/Movies/Dual (2024)/Dual.4K.mkv\n", encoding="utf-8")
        (dual_dir / "poster.jpg").write_bytes(b"JPG-DUAL")

        # 对应 StrmScrapeItem 索引行
        db.add_all(
            [
                StrmScrapeItem(rel_path="quark1/Movies/Solo (2024)/Solo.strm", file_name="Solo.strm", dir_rel="quark1/Movies/Solo (2024)", status="scraped", has_nfo=True),
                StrmScrapeItem(rel_path="quark1/Movies/Dual (2024)/Dual.1080p.strm", file_name="Dual.1080p.strm", dir_rel="quark1/Movies/Dual (2024)", status="scraped", has_nfo=True),
                StrmScrapeItem(rel_path="quark1/Movies/Dual (2024)/Dual.4K.strm", file_name="Dual.4K.strm", dir_rel="quark1/Movies/Dual (2024)", status="scraped", has_nfo=True),
            ]
        )
        db.commit()

        res = strm_delete_sync.apply_instant_cloud_delete_strm_sync(
            db,
            account=acc,
            deleted_items=[
                {"path": "/Media/Movies/Solo (2024)/Solo.mkv", "is_dir": False, "fid": "fs1"},
                {"path": "/Media/Movies/Dual (2024)/Dual.1080p.mkv", "is_dir": False, "fid": "fd1"},
            ],
            trigger="test_instant_delete",
        )
        db.commit()

        assert res["ok"] is True
        assert res["removed"] == 2
        assert res["removed_sidecars"] >= 3
        assert not solo_dir.exists(), "单版本空作品文件夹应被自动删除"
        assert not (dual_dir / "Dual.1080p.strm").exists()
        assert not (dual_dir / "Dual.1080p.nfo").exists()
        assert (dual_dir / "Dual.4K.strm").exists(), "多版本另一清晰度必须保留"
        assert (dual_dir / "poster.jpg").exists(), "多版本共享海报必须保留"

        remain_scrape = [r.rel_path for r in db.scalars(select(StrmScrapeItem)).all()]
        assert remain_scrape == ["quark1/Movies/Dual (2024)/Dual.4K.strm"]


def test_v2550_delete_sync_status_and_quick_enable_routes(monkeypatch):
    """验证 /api/dl302/strm/delete-sync/status 与 quick-enable 批量开启 115 实时删源且不破坏存量凭据。"""
    _eng, SessionCls = _make_memory_session()
    woke = {"count": 0}
    monkeypatch.setattr(
        "app.services.lsdir_engine.life_115_daemon.life_115_realtime_daemon.notify_config_changed",
        lambda: woke.__setitem__("count", woke["count"] + 1),
    )

    with SessionCls() as db:
        update_dl302_setting(
            db,
            payload={
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_auto_refresh_media": False,
            },
        )
        acc_ok = DriveAccount(
            name="115主盘",
            drive_type="115",
            cookie="UID=100;CID=200;SEID=300",
            config_json=json.dumps({"cookie": "UID=100;CID=200;SEID=300", "strm_scan_path": "/Media"}, ensure_ascii=False),
            enabled=True,
        )
        acc_no_ck = DriveAccount(
            name="115纯Open无Cookie",
            drive_type="115",
            cookie="",
            config_json=json.dumps({"open_access_token": "tok_xyz", "strm_scan_path": "/Media"}, ensure_ascii=False),
            enabled=True,
        )
        emby = ExternalMediaTarget(
            name="NAS-Emby",
            kind="emby",
            url="http://192.168.9.117:8096",
            token="test_key",
            enabled=True,
        )
        db.add_all([acc_ok, acc_no_ck, emby])
        db.commit()

    client = _build_client(SessionCls)
    r0 = client.get("/api/dl302/strm/delete-sync/status")
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["overall_ready"] == "off"
    assert d0["cloud115_total"] == 2
    assert d0["cloud115_ready"] == 0
    assert d0["media_servers_enabled_count"] == 1
    assert d0["file_manager_instant_sync"] is True

    r1 = client.post(
        "/api/dl302/strm/delete-sync/quick-enable",
        json={
            "enable_115_realtime": True,
            "enable_115_delete_sync": True,
            "interval_seconds": 45,
            "enable_auto_refresh_media": True,
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True
    assert d1["updated_accounts"] == ["115主盘"]
    assert d1["skipped_no_cookie"] == ["115纯Open无Cookie"]
    assert woke["count"] == 1
    assert d1["status"]["cloud115_ready"] == 1
    assert d1["status"]["strm_auto_refresh_media"] is True
    assert d1["status"]["overall_ready"] == "partial"

    # 校验存量凭据与扫描路径完好无损
    with SessionCls() as db:
        refreshed = db.scalar(select(DriveAccount).where(DriveAccount.name == "115主盘"))
        assert refreshed is not None
        cfg = json.loads(refreshed.config_json)
        assert cfg["cookie"] == "UID=100;CID=200;SEID=300"
        assert cfg["strm_scan_path"] == "/Media"
        assert cfg["life_realtime_enabled"] is True
        assert cfg["life_delete_sync_strm"] is True
        assert cfg["life_realtime_interval_seconds"] == 45
