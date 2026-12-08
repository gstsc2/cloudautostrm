"""v2.56.0 回归测试：
1. B-1 网盘媒体库重复去重（精确哈希+同体积 / 同作品同体积 / 排除 BDMV 与暂存 / 至少保留1份硬守卫 / 软删 + 0秒删 .strm/空目录 + StrmScrapeItem 裁剪）；
2. B-2 蓝光原盘识别与一键迁移（BDMV 整目录 / 独立 ISO 目录 / 散落 ISO 防误搬大类目录 / 目标重名跳过 / supports_move 拦截 / lsdir_cache 子树迁移 + .strm 迁移）；
3. 顺手修复：incremental_ops._flat_other_replica_exists() 在 flat 多号副本池下正确保留共享 .strm；
4. /api/library-governance/* REST 路由端到端冒烟。
"""

from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.router import api_router
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.strm_scrape import StrmScrapeItem
from app.services import bluray_migrate, library_dedup
from app.services.dl302_settings import get_or_create_dl302_setting, parse_dl302_config_kv, serialize_dl302_config_kv
from app.services.dl302_strm_parts import incremental_ops


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, SessionCls


def _set_test_strm_root(db, strm_root: Path, **kv_extra: str) -> None:
    st = get_or_create_dl302_setting(db)
    kv = parse_dl302_config_kv(st.config_kv)
    kv["StrmEnabled"] = "true"
    kv["StrmMode"] = "independent"
    kv["StrmLayout"] = kv_extra.pop("StrmLayout", "account")
    kv["StrmRootDir"] = str(strm_root)
    kv["StrmPrefixURL"] = kv_extra.pop("StrmPrefixURL", "http://127.0.0.1:5116")
    kv["StrmAutoRefreshMedia"] = "false"
    for k, v in kv_extra.items():
        kv[k] = v
    st.config_kv = serialize_dl302_config_kv(kv)
    db.flush()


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


# ---------------------------------------------------------------------------
# B-1: 网盘媒体库精准去重
# ---------------------------------------------------------------------------


def test_v2560_dedup_exact_hash_scan_and_smart_keep_priority(tmp_path: Path):
    """精确哈希+同体积扫描应排除暂存/BDMV/假哈希，智能推荐正式目录+已有NFO为保留项，且支持无哈希盘同作品同体积模式。"""
    _eng, SessionCls = _make_memory_session()
    strm_root = tmp_path / "strm_dedup_scan"
    win_nfo_dir = strm_root / "115主盘" / "电影" / "流浪地球 (2019)"
    win_nfo_dir.mkdir(parents=True, exist_ok=True)
    (win_nfo_dir / "流浪地球.strm").write_text("http://127.0.0.1:5116/dl2/115/电影/流浪地球 (2019)/流浪地球.mkv\n", encoding="utf-8")
    (win_nfo_dir / "流浪地球.nfo").write_text("<movie><title>流浪地球</title></movie>", encoding="utf-8")

    sha_ok = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4"
    sha_bdmv = "b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5"
    sha_other = "c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f6"
    size_5g = 5 * 1024 * 1024 * 1024

    with SessionCls() as db:
        _set_test_strm_root(db, strm_root)
        acc115 = DriveAccount(
            name="115主盘",
            drive_type="115",
            cookie="UID=1",
            config_json=json.dumps({"cookie": "UID=1", "strm_scan_path": "/媒体库"}, ensure_ascii=False),
            enabled=True,
        )
        acc_qk = DriveAccount(
            name="夸克盘",
            drive_type="quark",
            cookie="k=v",
            config_json=json.dumps({"cookie": "k=v", "strm_scan_path": "/媒体库"}, ensure_ascii=False),
            enabled=True,
        )
        db.add_all([acc115, acc_qk])
        db.flush()

        db.add_all(
            [
                # 115: 3 份真重复（规范库 + 副本目录 + 散落副本）+ 1 份暂存目录（应排除）
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="p1", fid="f_win",
                    name="流浪地球.mkv", full_path="/媒体库/电影/流浪地球 (2019)/流浪地球.mkv",
                    is_dir=False, size=size_5g, content_hash=sha_ok,
                ),
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="p2", fid="f_dup1",
                    name="流浪地球.mkv", full_path="/媒体库/电影/流浪地球 (2019) (1)/流浪地球.mkv",
                    is_dir=False, size=size_5g, content_hash=sha_ok.upper(),
                ),
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="p3", fid="f_dup2",
                    name="流浪地球_副本.mkv", full_path="/媒体库/电影/合集/流浪地球_副本.mkv",
                    is_dir=False, size=size_5g, content_hash=sha_ok,
                ),
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="p4", fid="f_stage",
                    name="流浪地球.mkv", full_path="/转存目录/流浪地球.mkv",
                    is_dir=False, size=size_5g, content_hash=sha_ok,
                ),
                # 115: BDMV 内部重复 m2ts（必须排除）
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="pb1", fid="fb1",
                    name="00001.m2ts", full_path="/媒体库/电影/原盘A/BDMV/STREAM/00001.m2ts",
                    is_dir=False, size=size_5g, content_hash=sha_bdmv,
                ),
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="pb2", fid="fb2",
                    name="00001.m2ts", full_path="/媒体库/电影/原盘B/BDMV/STREAM/00001.m2ts",
                    is_dir=False, size=size_5g, content_hash=sha_bdmv,
                ),
                # 115: 同体积不同哈希（exact_hash 不应合并）
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="p5", fid="f_diff",
                    name="流浪地球.mkv", full_path="/媒体库/电影/流浪地球_重压/流浪地球.mkv",
                    is_dir=False, size=size_5g, content_hash=sha_other,
                ),
                # 115: 全 0 占位哈希（不应误判）
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="p6", fid="f_z1",
                    name="测试片A.mkv", full_path="/媒体库/电影/A/测试片A.mkv",
                    is_dir=False, size=200 * 1024 * 1024, content_hash="0" * 32,
                ),
                DriveAccountLsdirCache(
                    account_id=acc115.id, drive_type="115", parent_fid="p7", fid="f_z2",
                    name="测试片B.mkv", full_path="/媒体库/电影/B/测试片B.mkv",
                    is_dir=False, size=200 * 1024 * 1024, content_hash="0" * 32,
                ),
                # 夸克: 无 hash 同电影同体积
                DriveAccountLsdirCache(
                    account_id=acc_qk.id, drive_type="quark", parent_fid="q1", fid="qf1",
                    name="沙丘.2021.2160p.mkv", full_path="/媒体库/电影/沙丘 (2021)/沙丘.2021.2160p.mkv",
                    is_dir=False, size=size_5g, content_hash=None,
                ),
                DriveAccountLsdirCache(
                    account_id=acc_qk.id, drive_type="quark", parent_fid="q2", fid="qf2",
                    name="沙丘.2021.2160p.mkv", full_path="/媒体库/电影/旧合集/沙丘.2021.2160p.mkv",
                    is_dir=False, size=size_5g, content_hash=None,
                ),
            ]
        )
        db.commit()

        # 1) 默认 exact_hash 仅命中 115 的 3 份完全同哈希同体积副本
        r_hash = library_dedup.scan_duplicate_cloud_media(db, mode="exact_hash", min_size_mb=50)
        assert r_hash["total_groups"] == 1
        assert r_hash["total_redundant_files"] == 2
        assert r_hash["total_reclaimable_bytes"] == 2 * size_5g
        grp = r_hash["groups"][0]
        assert grp["match_kind"] == "exact_hash"
        assert grp["copy_count"] == 3
        winner = [it for it in grp["items"] if it["recommended_keep"]][0]
        assert winner["fid"] == "f_win"
        assert winner["has_local_nfo"] is True

        # 2) both 模式同时抓出夸克无哈希的《沙丘 (2021)》同作品同体积组
        r_both = library_dedup.scan_duplicate_cloud_media(db, mode="both", min_size_mb=50)
        assert r_both["total_groups"] == 2
        qk_groups = [g for g in r_both["groups"] if g["account_name"] == "夸克盘"]
        assert len(qk_groups) == 1
        assert qk_groups[0]["match_kind"] == "same_work_same_size"
        qk_winner = [it for it in qk_groups[0]["items"] if it["recommended_keep"]][0]
        assert qk_winner["fid"] == "qf1"


def test_v2560_dedup_safety_guards_and_execute_with_strm_cleanup(tmp_path: Path, monkeypatch):
    """硬守卫拦截把保留项放进删除列表或删除全部副本；执行时软删云盘+清缓存+0秒删.strm/空目录+裁剪StrmScrapeItem。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    _eng, SessionCls = _make_memory_session()
    monkeypatch.setattr(library_dedup, "SessionLocal", SessionCls)
    monkeypatch.setattr(incremental_ops, "validate_strm_root_path", lambda p: str(p))

    strm_root = tmp_path / "strm_dedup_exec"
    keep_dir = strm_root / "115" / "电影" / "黑客帝国 (1999)"
    dup_dir = strm_root / "115" / "电影" / "黑客帝国 (1999) (1)"
    keep_dir.mkdir(parents=True, exist_ok=True)
    dup_dir.mkdir(parents=True, exist_ok=True)
    (keep_dir / "Matrix.strm").write_text("http://127.0.0.1:5116/dl2/115/电影/黑客帝国 (1999)/Matrix.mkv\n", encoding="utf-8")
    (keep_dir / "Matrix.nfo").write_text("<movie><title>Matrix</title></movie>", encoding="utf-8")
    (dup_dir / "Matrix.strm").write_text("http://127.0.0.1:5116/dl2/115/电影/黑客帝国 (1999) (1)/Matrix.mkv\n", encoding="utf-8")
    (dup_dir / "Matrix.nfo").write_text("<movie><title>Matrix Dup</title></movie>", encoding="utf-8")
    (dup_dir / "poster.jpg").write_bytes(b"JPG")

    size_4g = 4 * 1024 * 1024 * 1024
    sha_m = "11223344556677889900aabbccddeeff11223344"

    with SessionCls() as db:
        _set_test_strm_root(db, strm_root)
        acc = DriveAccount(
            name="115",
            drive_type="115",
            cookie="UID=1",
            config_json=json.dumps({"cookie": "UID=1", "strm_scan_path": "/媒体库"}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc)
        db.flush()
        r_keep = DriveAccountLsdirCache(
            account_id=acc.id, drive_type="115", parent_fid="pk", fid="fk",
            name="Matrix.mkv", full_path="/媒体库/电影/黑客帝国 (1999)/Matrix.mkv",
            is_dir=False, size=size_4g, content_hash=sha_m,
        )
        r_dup = DriveAccountLsdirCache(
            account_id=acc.id, drive_type="115", parent_fid="pd", fid="fd",
            name="Matrix.mkv", full_path="/媒体库/电影/黑客帝国 (1999) (1)/Matrix.mkv",
            is_dir=False, size=size_4g, content_hash=sha_m,
        )
        db.add_all([r_keep, r_dup])
        db.add_all(
            [
                StrmScrapeItem(rel_path="115/电影/黑客帝国 (1999)/Matrix.strm", file_name="Matrix.strm", dir_rel="115/电影/黑客帝国 (1999)", status="scraped", has_nfo=True),
                StrmScrapeItem(rel_path="115/电影/黑客帝国 (1999) (1)/Matrix.strm", file_name="Matrix.strm", dir_rel="115/电影/黑客帝国 (1999) (1)", status="scraped", has_nfo=True),
            ]
        )
        db.commit()
        acc_id, keep_id, dup_id = acc.id, r_keep.id, r_dup.id

        # 负向测试 1: keep_id 同时在 delete_ids → 拦截
        with pytest.raises(ApiError) as ei1:
            library_dedup._validate_dedup_delete_plan(
                db, groups=[{"account_id": acc_id, "keep_id": keep_id, "delete_ids": [keep_id, dup_id]}]
            )
        assert ei1.value.code == "LIBRARY_DEDUP_SAFETY_BLOCKED"

        # 负向测试 2: 不存在的 keep_id → 拦截
        with pytest.raises(ApiError) as ei2:
            library_dedup._validate_dedup_delete_plan(
                db, groups=[{"account_id": acc_id, "keep_id": 99999, "delete_ids": [dup_id]}]
            )
        assert ei2.value.code == "LIBRARY_DEDUP_SAFETY_BLOCKED"

        per_account, planned_bytes = library_dedup._validate_dedup_delete_plan(
            db, groups=[{"account_id": acc_id, "keep_id": keep_id, "delete_ids": [dup_id]}]
        )
        assert planned_bytes == size_4g

    trashed_calls: list[dict] = []

    def _fake_trash(db_s, *, account_id, fids=None, paths=None, permanent=False, sync_strm_delete=True, **kw):
        assert permanent is False
        assert sync_strm_delete is False
        trashed_calls.append({"account_id": account_id, "fids": list(fids or []), "paths": list(paths or [])})
        return {"ok": True, "trashed_count": len(paths or []), "errors": []}

    monkeypatch.setattr(library_dedup.drive_trash, "trash_drive_files", _fake_trash)
    monkeypatch.setattr(library_dedup, "notify_mutation", lambda *a, **kw: None)

    job_id = "test-dedup-1"
    with library_dedup._JOBS_LOCK:
        library_dedup._JOBS[job_id] = {"job_id": job_id, "finished": False}
    res = library_dedup._execute_dedup_job(
        job_id,
        per_account=per_account,
        sync_strm=True,
        deleted_by="admin",
        cancel_ev=threading.Event(),
        ctx=SimpleNamespace(cancelled=False),
    )

    assert res["status"] == "completed"
    assert res["deleted_cloud"] == 1
    assert res["reclaimed_bytes"] == size_4g
    assert res["removed_strm"] == 1
    assert trashed_calls == [{"account_id": acc_id, "fids": ["fd"], "paths": ["/媒体库/电影/黑客帝国 (1999) (1)/Matrix.mkv"]}]
    assert (keep_dir / "Matrix.strm").exists()
    assert (keep_dir / "Matrix.nfo").exists()
    assert not dup_dir.exists(), "单版本重复副本目录应连同残余海报一起被删除"

    with SessionCls() as db:
        rem_cache = [r.full_path for r in db.scalars(select(DriveAccountLsdirCache)).all()]
        assert rem_cache == ["/媒体库/电影/黑客帝国 (1999)/Matrix.mkv"]
        rem_scrape = [r.rel_path for r in db.scalars(select(StrmScrapeItem)).all()]
        assert rem_scrape == ["115/电影/黑客帝国 (1999)/Matrix.strm"]


# ---------------------------------------------------------------------------
# B-2: 蓝光原盘（BDMV / .iso）识别与迁移
# ---------------------------------------------------------------------------


def test_v2560_bluray_scan_bdmv_solo_iso_and_mixed_iso_protection():
    """精准识别 BDMV 文件夹、独立 ISO 作品文件夹与大类目录中散落的 ISO（绝不搬大类目录），自动跳过目标目录与不安全根。"""
    _eng, SessionCls = _make_memory_session()
    gb = 1024 * 1024 * 1024

    with SessionCls() as db:
        acc115 = DriveAccount(name="115主盘", drive_type="115", cookie="UID=1", config_json="{}", enabled=True)
        acc_baidu = DriveAccount(name="百度盘", drive_type="baidu", cookie="BDUSS=v", config_json="{}", enabled=True)
        db.add_all([acc115, acc_baidu])
        db.flush()

        db.add_all(
            [
                # 1. BDMV 文件夹原盘（整目录移动）
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="d_av", name="阿凡达 (2009) BluRay", full_path="/媒体库/电影/阿凡达 (2009) BluRay", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_av", fid="d_av_bdmv", name="BDMV", full_path="/媒体库/电影/阿凡达 (2009) BluRay/BDMV", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_av", fid="d_av_cert", name="CERTIFICATE", full_path="/媒体库/电影/阿凡达 (2009) BluRay/CERTIFICATE", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_av_bdmv", fid="f_av_m2ts", name="00001.m2ts", full_path="/媒体库/电影/阿凡达 (2009) BluRay/BDMV/STREAM/00001.m2ts", is_dir=False, size=60 * gb),
                # 2. 独立 ISO 作品目录（整目录移动）
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="d_tit", name="泰坦尼克号 (1997) UHD", full_path="/媒体库/电影/泰坦尼克号 (1997) UHD", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_tit", fid="f_tit_iso", name="Titanic.1997.UHD.iso", full_path="/媒体库/电影/泰坦尼克号 (1997) UHD/Titanic.1997.UHD.iso", is_dir=False, size=50 * gb),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_tit", fid="f_tit_jpg", name="poster.jpg", full_path="/媒体库/电影/泰坦尼克号 (1997) UHD/poster.jpg", is_dir=False, size=500_000),
                # 3. 混放在 /媒体库/电影 大类目录下的散落 ISO（必须降级为单文件移入新子目录，严禁搬 /媒体库/电影）
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pr", fid="pm", name="电影", full_path="/媒体库/电影", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="f_mix_iso", name="黑客帝国.1999.UHD.iso", full_path="/媒体库/电影/黑客帝国.1999.UHD.iso", is_dir=False, size=40 * gb),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="f_mix_mkv", name="普通电影.2024.mkv", full_path="/媒体库/电影/普通电影.2024.mkv", is_dir=False, size=5 * gb),
                # 4. 小软件 ISO（100MB < 1024MB 应忽略）
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="f_small_iso", name="tool.iso", full_path="/媒体库/电影/tool.iso", is_dir=False, size=100 * 1024 * 1024),
                # 5. 已在目标蓝光目录（应幂等跳过）
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pb", fid="d_done", name="已有原盘", full_path="/媒体库/蓝光原盘/已有原盘", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_done", fid="d_done_bdmv", name="BDMV", full_path="/媒体库/蓝光原盘/已有原盘/BDMV", is_dir=True),
                # 6. 不安全的浅层根目录（/电影/BDMV → 应跳过保护）
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="p_root", fid="d_bad_bdmv", name="BDMV", full_path="/电影/BDMV", is_dir=True),
                # 7. 百度盘 ISO（supports_move=False 仅预览标注）
                DriveAccountLsdirCache(account_id=acc_baidu.id, drive_type="baidu", parent_fid="pbd", fid="fbd_iso", name="星际穿越.2014.UHD.iso", full_path="/媒体库/电影/星际穿越/星际穿越.2014.UHD.iso", is_dir=False, size=45 * gb),
                DriveAccountLsdirCache(account_id=acc_baidu.id, drive_type="baidu", parent_fid="pbd_m", fid="dbd_work", name="星际穿越", full_path="/媒体库/电影/星际穿越", is_dir=True),
            ]
        )
        db.commit()

        res = bluray_migrate.scan_bluray_discs(db, target_dir="/媒体库/蓝光原盘", min_iso_size_mb=1024)
        assert res["total_found"] == 4
        assert res["bdmv_count"] == 1
        assert res["iso_count"] == 3
        assert res["skipped_already_in_target"] == 1
        assert res["skipped_unsafe_root"] == 1

        by_src = {it["source_path"]: it for it in res["items"]}
        av = by_src["/媒体库/电影/阿凡达 (2009) BluRay"]
        assert av["kind"] == "bdmv_dir" and av["move_unit"] == "dir"
        assert av["dest_path"] == "/媒体库/蓝光原盘/阿凡达 (2009) BluRay"
        assert av["has_certificate"] is True and av["has_m2ts"] is True and av["size_bytes"] == 60 * gb

        tit = by_src["/媒体库/电影/泰坦尼克号 (1997) UHD"]
        assert tit["kind"] == "iso_dir" and tit["move_unit"] == "dir"
        assert tit["dest_path"] == "/媒体库/蓝光原盘/泰坦尼克号 (1997) UHD"

        mix = by_src["/媒体库/电影/黑客帝国.1999.UHD.iso"]
        assert mix["kind"] == "iso_file" and mix["move_unit"] == "file"
        assert mix["dest_parent_dir"] == "/媒体库/蓝光原盘/黑客帝国.1999.UHD"
        assert mix["dest_path"] == "/媒体库/蓝光原盘/黑客帝国.1999.UHD/黑客帝国.1999.UHD.iso"

        iso_bd = by_src["/媒体库/电影/星际穿越"]
        assert iso_bd["supports_move"] is False


def test_v2560_bluray_execute_move_cache_relocate_and_strm_update_and_conflict_skip(tmp_path: Path, monkeypatch):
    """蓝光执行引擎应原子移动、跳过目标重名、同步迁移 lsdir_cache 后代子树与本地 .strm，并拦截不支持移动的网盘。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    _eng, SessionCls = _make_memory_session()
    monkeypatch.setattr(bluray_migrate, "SessionLocal", SessionCls)
    monkeypatch.setattr(incremental_ops, "validate_strm_root_path", lambda p: str(p))

    strm_root = tmp_path / "strm_bluray"
    old_strm = strm_root / "115" / "电影" / "黑客帝国.1999.UHD.iso".replace(".iso", ".strm")
    old_strm.parent.mkdir(parents=True, exist_ok=True)
    old_strm.write_text("http://127.0.0.1:5116/dl2/115/电影/黑客帝国.1999.UHD.iso\n", encoding="utf-8")

    gb = 1024 * 1024 * 1024
    with SessionCls() as db:
        _set_test_strm_root(db, strm_root)
        acc115 = DriveAccount(
            name="115",
            drive_type="115",
            cookie="UID=1",
            config_json=json.dumps({"cookie": "UID=1", "strm_scan_path": "/媒体库"}, ensure_ascii=False),
            enabled=True,
        )
        acc_baidu = DriveAccount(name="百度盘", drive_type="baidu", cookie="BDUSS=v", config_json="{}", enabled=True)
        db.add_all([acc115, acc_baidu])
        db.flush()

        db.add_all(
            [
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="d_av", name="阿凡达 (2009)", full_path="/媒体库/电影/阿凡达 (2009)", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_av", fid="d_av_b", name="BDMV", full_path="/媒体库/电影/阿凡达 (2009)/BDMV", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_av_b", fid="f_av_m", name="00001.m2ts", full_path="/媒体库/电影/阿凡达 (2009)/BDMV/STREAM/00001.m2ts", is_dir=False, size=50 * gb),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="f_iso", name="黑客帝国.1999.UHD.iso", full_path="/媒体库/电影/黑客帝国.1999.UHD.iso", is_dir=False, size=40 * gb),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="pm", fid="d_dup", name="已存在同名", full_path="/媒体库/电影/已存在同名", is_dir=True),
                DriveAccountLsdirCache(account_id=acc115.id, drive_type="115", parent_fid="d_dup", fid="d_dup_b", name="BDMV", full_path="/媒体库/电影/已存在同名/BDMV", is_dir=True),
            ]
        )
        db.commit()
        acc115_id, acc_bd_id = acc115.id, acc_baidu.id

        # 负向测试：baidu 不支持云端移动 → BLURAY_MOVE_UNSUPPORTED
        with pytest.raises(ApiError) as ei_unsup:
            bluray_migrate._validate_bluray_plan(
                db,
                target_dir="/媒体库/蓝光原盘",
                items=[{"account_id": acc_bd_id, "source_path": "/媒体库/电影/X", "move_unit": "dir"}],
            )
        assert ei_unsup.value.code == "BLURAY_MOVE_UNSUPPORTED"

        # 负向测试：目标目录嵌套在源目录内部 → BLURAY_TARGET_INVALID
        with pytest.raises(ApiError) as ei_nest:
            bluray_migrate._validate_bluray_plan(
                db,
                target_dir="/媒体库/电影/阿凡达 (2009)/子蓝光",
                items=[{"account_id": acc115_id, "source_path": "/媒体库/电影/阿凡达 (2009)", "move_unit": "dir"}],
            )
        assert ei_nest.value.code == "BLURAY_TARGET_INVALID"

        eff_target, per_account = bluray_migrate._validate_bluray_plan(
            db,
            target_dir="/媒体库/蓝光原盘",
            items=[
                {"account_id": acc115_id, "source_path": "/媒体库/电影/阿凡达 (2009)", "source_fid": "d_av", "move_unit": "dir", "size_bytes": 50 * gb},
                {"account_id": acc115_id, "source_path": "/媒体库/电影/黑客帝国.1999.UHD.iso", "source_fid": "f_iso", "move_unit": "file", "size_bytes": 40 * gb},
                {"account_id": acc115_id, "source_path": "/媒体库/电影/已存在同名", "source_fid": "d_dup", "move_unit": "dir", "size_bytes": 30 * gb},
            ],
        )

    moved_calls: list[tuple[list[str], str]] = []

    class FakeAdapter:
        supports_move = True

        def move_files(self, fids, to_pdir_fid):
            moved_calls.append((list(fids), str(to_pdir_fid)))
            return {"code": 0, "message": "ok"}

    monkeypatch.setattr(bluray_migrate, "_load_adapter_for_move", lambda _acc: FakeAdapter())
    monkeypatch.setattr(bluray_migrate.applier, "resolve_fid_with_fallback", lambda _ad, p: {
        "/媒体库/电影/阿凡达 (2009)": "d_av",
        "/媒体库/电影/黑客帝国.1999.UHD.iso": "f_iso",
        "/媒体库/电影/已存在同名": "d_dup",
    }.get(p))
    monkeypatch.setattr(bluray_migrate.applier, "ensure_dir_path", lambda _ad, p, _c, create=True: f"fid:{p}")
    monkeypatch.setattr(
        bluray_migrate.applier,
        "list_dir_names",
        lambda _ad, pdir_fid, only_files=False: {"已存在同名"} if pdir_fid == "fid:/媒体库/蓝光原盘" else set(),
    )
    monkeypatch.setattr(bluray_migrate.applier, "verify_move_landed", lambda *a, **kw: (True, ""))
    monkeypatch.setattr(bluray_migrate, "notify_mutation", lambda *a, **kw: None)

    job_id = "test-bluray-1"
    with bluray_migrate._JOBS_LOCK:
        bluray_migrate._JOBS[job_id] = {"job_id": job_id, "finished": False}
    res = bluray_migrate._execute_bluray_job(
        job_id,
        target_dir=eff_target,
        per_account=per_account,
        conflict_policy="skip",
        sync_strm=True,
        cancel_ev=threading.Event(),
        ctx=SimpleNamespace(cancelled=False),
    )

    assert res["status"] == "completed"
    assert res["moved"] == 2
    assert res["skipped"] == 1
    assert res["failed"] == 0
    assert moved_calls == [
        (["d_av"], "fid:/媒体库/蓝光原盘"),
        (["f_iso"], "fid:/媒体库/蓝光原盘/黑客帝国.1999.UHD"),
    ]

    # 校验 lsdir_cache 已同步迁移目录及 BDMV 后代路径
    with SessionCls() as db:
        paths_now = sorted(r.full_path for r in db.scalars(select(DriveAccountLsdirCache)).all())
        assert "/媒体库/蓝光原盘/阿凡达 (2009)" in paths_now
        assert "/媒体库/蓝光原盘/阿凡达 (2009)/BDMV" in paths_now
        assert "/媒体库/蓝光原盘/阿凡达 (2009)/BDMV/STREAM/00001.m2ts" in paths_now
        assert "/媒体库/蓝光原盘/黑客帝国.1999.UHD/黑客帝国.1999.UHD.iso" in paths_now
        assert "/媒体库/电影/阿凡达 (2009)" not in paths_now

    # 校验 ISO 对应 .strm 已从旧路径清理并在新蓝光路径生成
    new_strm = strm_root / "115" / "蓝光原盘" / "黑客帝国.1999.UHD" / "黑客帝国.1999.UHD.strm"
    assert not old_strm.exists()
    assert new_strm.is_file()
    assert "蓝光原盘" in new_strm.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Bonus Fix: flat 布局多号副本池删除保护（修复 DriveAccountLsdirCache.parent_path 错误）
# ---------------------------------------------------------------------------


def test_v2560_flat_replica_protection_bugfix(tmp_path: Path, monkeypatch):
    """flat 融合布局下两个 115 账号均有同一路径影片时，删除 1 号副本必须保留共享 .strm 不误删。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    _eng, SessionCls = _make_memory_session()
    monkeypatch.setattr(incremental_ops, "validate_strm_root_path", lambda p: str(p))

    strm_root = tmp_path / "strm_flat_rep"
    shared_strm = strm_root / "Movies" / "Shared.strm"
    shared_strm.parent.mkdir(parents=True, exist_ok=True)
    shared_strm.write_text("http://127.0.0.1:5116/dl2/115/Movies/Shared.mkv\n", encoding="utf-8")

    with SessionCls() as db:
        _set_test_strm_root(db, strm_root, StrmLayout="flat")
        a1 = DriveAccount(
            name="115-A", drive_type="115", cookie="UID=1",
            config_json=json.dumps({"cookie": "UID=1", "strm_scan_path": "/Media"}, ensure_ascii=False),
            enabled=True,
        )
        a2 = DriveAccount(
            name="115-B", drive_type="115", cookie="UID=2",
            config_json=json.dumps({"cookie": "UID=2", "strm_scan_path": "/Media"}, ensure_ascii=False),
            enabled=True,
        )
        db.add_all([a1, a2])
        db.flush()
        # a2 仍持有同路径副本
        db.add(
            DriveAccountLsdirCache(
                account_id=a2.id, drive_type="115", parent_fid="pm", fid="f2",
                name="Shared.mkv", full_path="/Media/Movies/Shared.mkv", is_dir=False, size=1000,
            )
        )
        db.commit()

        res = incremental_ops.apply_incremental_strm_ops(
            db,
            account=a1,
            ops=[incremental_ops.IncrementalStrmOp(op="delete", full_path="/Media/Movies/Shared.mkv", is_dir=False)],
            allow_delete=True,
            trigger="test_flat_replica",
        )
        assert res["removed"] == 0
        assert shared_strm.is_file(), "2 号账号仍持有同路径副本，flat 共享 .strm 严禁误删"


# ---------------------------------------------------------------------------
# REST Routes 端到端冒烟
# ---------------------------------------------------------------------------


def test_v2560_governance_rest_routes_smoke():
    _eng, SessionCls = _make_memory_session()
    client = _build_client(SessionCls)

    r1 = client.post("/api/library-governance/dedup/scan", json={"mode": "exact_hash", "min_size_mb": 50})
    assert r1.status_code == 200 and r1.json()["ok"] is True

    r2 = client.get("/api/library-governance/dedup/jobs/latest")
    assert r2.status_code == 200 and r2.json()["ok"] is True

    r3 = client.post("/api/library-governance/bluray/scan", json={"target_dir": "/媒体库/蓝光原盘"})
    assert r3.status_code == 200 and r3.json()["ok"] is True

    r4 = client.get("/api/library-governance/bluray/jobs/latest")
    assert r4.status_code == 200 and r4.json()["ok"] is True
