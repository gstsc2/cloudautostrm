"""跨平台 STRM 原地改写（保 NFO/海报/字幕 + ZIP 回滚）与只读本地元数据导入回归测试。"""

from __future__ import annotations

import json
from pathlib import Path
import time
from types import SimpleNamespace
import zipfile

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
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
from app.services.dl302_settings import update_dl302_setting
from app.services.dl302_strm_parts import platform_migrate


@pytest.fixture()
def migrate_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XXM_TESTING", "1")
    data_dir = tmp_path / "app_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path / "allowed"))

    allowed_root = tmp_path / "allowed"
    allowed_root.mkdir(parents=True, exist_ok=True)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionTesting = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionTesting()

    monkeypatch.setattr(platform_migrate, "SessionLocal", SessionTesting)

    # 清理模块内作业状态
    with platform_migrate._MIGRATE_JOBS_LOCK:
        platform_migrate._MIGRATE_JOBS.clear()
        platform_migrate._MIGRATE_CANCEL_EVENTS.clear()

    # 配置 115 账号与 STRM 设置（开启极速秒开签名锚点）
    strm_dir = allowed_root / "strm_root"
    strm_dir.mkdir(parents=True, exist_ok=True)
    update_dl302_setting(
        db,
        payload={
            "strm_enabled": True,
            "strm_mode": "independent",
            "strm_layout": "account",
            "strm_prefix_url": "http://192.168.9.117:5116",
            "strm_embed_fid_anchor": True,
        },
    )
    acc = DriveAccount(
        name="115",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "strm_scan_path": "/Emby"}, ensure_ascii=False),
        enabled=True,
        is_default=True,
    )
    db.add(acc)
    db.flush()

    cache_rows = [
        # 1. Level 1: P115StrmHelper pickcode 直连（刻意放不同目录测试 ID 直连命中）
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="fid_1001",
            pick_code="pc115abc1",
            full_path="/Emby/电影/科幻/沙丘 (2021)/沙丘 (2021).mkv",
            name="沙丘 (2021).mkv",
            is_dir=False,
            size=1024 * 1024 * 500,
        ),
        # 2. Level 2: CMS / OpenList 相对路径偏移（旧目录多了一层 Emby/）
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="fid_1002",
            pick_code="pc115abc2",
            full_path="/Emby/电影/动画电影/B-八仙！-2026-[tmdb=1633056]/八仙！.2026.2160p.mkv",
            name="八仙！.2026.2160p.mkv",
            is_dir=False,
            size=1024 * 1024 * 800,
        ),
        # 3. Level 2b: CD2 URL 编码路径匹配
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="fid_1003",
            pick_code="pc115abc3",
            full_path="/Emby/剧集/三体 (2023)/Season 01/三体 S01E01.mkv",
            name="三体 S01E01.mkv",
            is_dir=False,
            size=1024 * 1024 * 300,
        ),
        # 4. Level 3: 唯一父目录+文件名兜底
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="fid_1004",
            pick_code="pc115abc4",
            full_path="/Emby/电影/华语/流浪地球2 (2023)/流浪地球2.2023.mkv",
            name="流浪地球2.2023.mkv",
            is_dir=False,
            size=1024 * 1024 * 900,
        ),
        # 5. 同名歧义（两处同名同父目录 -> 必须 ambiguous 跳过不乱配）
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="fid_dup1",
            pick_code="pcdup1",
            full_path="/Emby/A区/重复片 (2020)/重复片.mkv",
            name="重复片.mkv",
            is_dir=False,
            size=100,
        ),
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="fid_dup2",
            pick_code="pcdup2",
            full_path="/Emby/B区/重复片 (2020)/重复片.mkv",
            name="重复片.mkv",
            is_dir=False,
            size=200,
        ),
    ]
    db.add_all(cache_rows)
    db.commit()

    all_perms = {code for code, _desc in PERMISSIONS_SEED}
    fake_user = CurrentUser(
        user=SimpleNamespace(id=1, username="mig_admin", is_active=True),
        roles=["admin"],
        permissions=all_perms,
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: fake_user
    client = TestClient(app)

    try:
        yield {
            "client": client,
            "db": db,
            "allowed_root": allowed_root,
            "strm_dir": strm_dir,
            "data_dir": data_dir,
            "account": acc,
        }
    finally:
        db.close()
        engine.dispose()


def _wait_job_done(client: TestClient, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get("/api/dl302/strm/migrate/jobs/active")
        assert res.status_code == 200
        job = res.json().get("job")
        if job and job.get("finished"):
            return res.json()
        time.sleep(0.05)
    raise AssertionError("migration job timed out")


def test_mode1_in_place_rewrite_preserves_nfo_and_supports_rollback(migrate_env):
    client: TestClient = migrate_env["client"]
    allowed_root: Path = migrate_env["allowed_root"]
    cms_dir = allowed_root / "cms_115"

    # 构造混合旧平台 .strm + 伴随本地元数据（NFO / 海报 / 字幕）
    f1 = cms_dir / "自定义目录" / "沙丘 (2021)" / "沙丘.strm"
    f1_nfo = f1.with_name("movie.nfo")
    f1_poster = f1.with_name("poster.jpg")
    f1_sub = f1.with_name("沙丘.chs.ass")

    f2 = cms_dir / "Emby" / "电影" / "动画电影" / "B-八仙！-2026-[tmdb=1633056]" / "八仙！.2026.2160p.strm"
    f2_nfo = f2.with_name("movie.nfo")

    f3 = cms_dir / "剧集旧名" / "三体" / "S01E01.strm"
    f4 = cms_dir / "随便分类" / "流浪地球2 (2023)" / "流浪地球2.2023.strm"
    f_dup = cms_dir / "未知区" / "重复片 (2020)" / "重复片.strm"
    f_unmatched = cms_dir / "已删老片" / "不存在.strm"

    old_contents = {
        f1: "http://192.168.9.117:3000/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=pc115abc1\n",
        f2: "http://192.168.9.117:9527/d/115/Emby/电影/动画电影/B-八仙！-2026-[tmdb=1633056]/八仙！.2026.2160p.mkv\n",
        f3: "http://192.168.9.117:19798/static/http/127.0.0.1:19798/False/%2F115%2FEmby%2F%E5%89%A7%E9%9B%86%2F%E4%B8%89%E4%BD%93%20(2023)%2FSeason%2001%2F%E4%B8%89%E4%BD%93%20S01E01.mkv\n",
        f4: "http://192.168.9.117:5244/d/other_name/流浪地球2.2023.mkv\n",
        f_dup: "http://192.168.9.117:9527/d/unknown/重复片.mkv\n",
        f_unmatched: "http://192.168.9.117:9527/d/deleted/不存在.mkv\n",
    }
    for fp, text in old_contents.items():
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8")

    nfo_bytes = b"<movie><title>Dune</title><tmdbid>438631</tmdbid></movie>"
    poster_bytes = b"\xff\xd8\xff\xe0FAKE_JPEG_DATA"
    sub_bytes = b"[Script Info]\nTitle: Chinese\n"
    f1_nfo.write_bytes(nfo_bytes)
    f1_poster.write_bytes(poster_bytes)
    f1_sub.write_bytes(sub_bytes)
    f2_nfo.write_bytes(b"<movie><title>Baxian</title></movie>")

    # 1. 目录浏览接口
    br = client.get("/api/dl302/strm/migrate/browse-dirs", params={"path": str(allowed_root)})
    assert br.status_code == 200, br.text
    by_name = {e["name"]: e for e in br.json()["entries"]}
    assert "cms_115" in by_name
    assert by_name["cms_115"]["writable"] is True

    # 2. 预演（Dry-Run）不写盘
    prev = client.post(
        "/api/dl302/strm/migrate/preview",
        json={"mode": "rewrite_strm", "target_dir": str(cms_dir)},
    )
    assert prev.status_code == 200, prev.text
    pdata = prev.json()
    assert pdata["writable"] is True
    assert pdata["counts"]["scanned"] == 6
    assert pdata["counts"]["will_rewrite"] == 4
    assert pdata["counts"]["id_direct"] == 1
    assert pdata["counts"]["ambiguous"] == 1
    assert pdata["counts"]["unmatched"] == 1
    # Dry-run 绝不改磁盘
    assert f1.read_text(encoding="utf-8") == old_contents[f1]

    # 3. 正式提交异步原地改写 + ZIP 备份
    sub = client.post(
        "/api/dl302/strm/migrate/jobs",
        json={"mode": "rewrite_strm", "target_dir": str(cms_dir), "backup": True},
    )
    assert sub.status_code == 200, sub.text
    final_state = _wait_job_done(client)
    job = final_state["job"]
    assert job["status"] == "completed"
    assert job["rewritten"] == 4
    assert job["ambiguous"] == 1
    assert job["unmatched"] == 1
    backup_name = job["backup_filename"]
    assert backup_name and backup_name.endswith(".zip")

    # 4. 校验 4 个匹配文件均被改写为带 HMAC 签名的 /dl2/115/... 链接
    for fp in (f1, f2, f3, f4):
        new_line = fp.read_text(encoding="utf-8").strip()
        assert new_line.startswith("http://192.168.9.117:5116/dl2/115/"), new_line
        assert "sig=" in new_line and "fid=" in new_line, new_line

    # 5. 校验 NFO / 海报 / 字幕 / 歧义项 / 未匹配项 100% 字节级原样保留、零删除
    assert f1_nfo.read_bytes() == nfo_bytes
    assert f1_poster.read_bytes() == poster_bytes
    assert f1_sub.read_bytes() == sub_bytes
    assert f2_nfo.read_bytes() == b"<movie><title>Baxian</title></movie>"
    assert f_dup.read_text(encoding="utf-8") == old_contents[f_dup]
    assert f_unmatched.read_text(encoding="utf-8") == old_contents[f_unmatched]

    # 6. 一键回滚 ZIP 备份 -> 全部 .strm 完整恢复原貌
    rb = client.post(
        "/api/dl302/strm/migrate/rollback",
        json={"backup_filename": backup_name, "target_dir": str(cms_dir)},
    )
    assert rb.status_code == 200, rb.text
    assert rb.json()["restored"] == 4
    for fp, orig_text in old_contents.items():
        assert fp.read_text(encoding="utf-8") == orig_text


def test_mode2_readonly_metadata_import_alignment_and_filters(migrate_env):
    client: TestClient = migrate_env["client"]
    allowed_root: Path = migrate_env["allowed_root"]
    strm_dir: Path = migrate_env["strm_dir"]

    # 目标目录已有 cloudautostrm 生成的 /strm/115/电影/沙丘 (2021)/沙丘.strm + 一个已存在的 poster.jpg
    dst_movie_dir = strm_dir / "115" / "电影" / "沙丘 (2021)"
    dst_movie_dir.mkdir(parents=True, exist_ok=True)
    dst_strm = dst_movie_dir / "沙丘.strm"
    dst_strm.write_text("http://192.168.9.117:5116/dl2/115/Emby/电影/沙丘.mkv\n", encoding="utf-8")
    dst_existing_poster = dst_movie_dir / "poster.jpg"
    dst_existing_poster.write_bytes(b"NEW_POSTER_KEEP")

    # 源 CMS 目录（模拟 /media/115，多了一层 Emby/）
    src_cms = allowed_root / "media_115"
    src_movie_dir = src_cms / "Emby" / "电影" / "沙丘 (2021)"
    src_movie_dir.mkdir(parents=True, exist_ok=True)
    (src_movie_dir / "沙丘.strm").write_text("http://old-cms:9527/old.mkv\n", encoding="utf-8")
    (src_movie_dir / "movie.nfo").write_bytes(b"<movie><title>Dune</title></movie>")
    (src_movie_dir / "fanart.jpg").write_bytes(b"OLD_FANART_DATA")
    (src_movie_dir / "poster.jpg").write_bytes(b"OLD_POSTER_SHOULD_SKIP")
    (src_movie_dir / "沙丘.chs.srt").write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    (src_movie_dir / "fake_video.mkv").write_bytes(b"VIDEO_MUST_SKIP")

    # 废片目录（目标 STRM 库中不存在对应 .strm）
    orphan_src = src_cms / "Emby" / "电影" / "已删废片 (2018)"
    orphan_src.mkdir(parents=True, exist_ok=True)
    (orphan_src / "movie.nfo").write_bytes(b"<movie><title>Orphan</title></movie>")

    # 1. 预演自动对齐 Emby/ -> 115/
    prev = client.post(
        "/api/dl302/strm/migrate/preview",
        json={
            "mode": "import_metadata",
            "source_dir": str(src_cms),
            "target_dir": str(strm_dir),
            "only_matched_strm_dirs": True,
            "overwrite_existing": False,
            "transfer_mode": "auto",
        },
    )
    assert prev.status_code == 200, prev.text
    pdata = prev.json()
    assert pdata["alignment"]["strip_prefix"].lower() == "emby/"
    assert pdata["alignment"]["prepend_prefix"] == "115/"
    assert pdata["counts"]["will_import"] == 3  # movie.nfo, fanart.jpg, 沙丘.chs.srt
    assert pdata["counts"]["skipped_existing"] == 1  # poster.jpg
    assert pdata["counts"]["skipped_unmatched_dir"] == 1  # 已删废片/movie.nfo

    # 2. 执行导入
    sub = client.post(
        "/api/dl302/strm/migrate/jobs",
        json={
            "mode": "import_metadata",
            "source_dir": str(src_cms),
            "target_dir": str(strm_dir),
            "only_matched_strm_dirs": True,
            "overwrite_existing": False,
            "transfer_mode": "auto",
        },
    )
    assert sub.status_code == 200, sub.text
    final_state = _wait_job_done(client)
    job = final_state["job"]
    assert job["status"] == "completed"
    assert job["copied"] + job["hardlinked"] == 3

    # 3. 验证导入结果与严格防覆盖/防搬废片/防搬 .strm 与视频
    assert (dst_movie_dir / "movie.nfo").read_bytes() == b"<movie><title>Dune</title></movie>"
    assert (dst_movie_dir / "fanart.jpg").read_bytes() == b"OLD_FANART_DATA"
    assert (dst_movie_dir / "沙丘.chs.srt").exists()
    assert dst_existing_poster.read_bytes() == b"NEW_POSTER_KEEP"
    assert dst_strm.read_text(encoding="utf-8").startswith("http://192.168.9.117:5116/dl2/115/")
    assert not (dst_movie_dir / "fake_video.mkv").exists()
    assert not (strm_dir / "115" / "电影" / "已删废片 (2018)").exists()


def test_security_guards_path_traversal_overlap_and_zip_slip(migrate_env):
    client: TestClient = migrate_env["client"]
    allowed_root: Path = migrate_env["allowed_root"]
    strm_dir: Path = migrate_env["strm_dir"]
    data_dir: Path = migrate_env["data_dir"]

    # 1. 拦截敏感目录与 .. 路径遍历
    r1 = client.post("/api/dl302/strm/migrate/preview", json={"mode": "rewrite_strm", "target_dir": "/etc"})
    assert r1.status_code == 400 and r1.json()["code"] == "STRM_MIGRATE_DIR_INVALID"

    r2 = client.post("/api/dl302/strm/migrate/preview", json={"mode": "rewrite_strm", "target_dir": f"{strm_dir}/../.."})
    assert r2.status_code == 400 and r2.json()["code"] == "STRM_MIGRATE_DIR_INVALID"

    r3 = client.post("/api/dl302/strm/migrate/preview", json={"mode": "rewrite_strm", "target_dir": str(data_dir)})
    assert r3.status_code == 400 and r3.json()["code"] == "STRM_MIGRATE_DIR_INVALID"

    # 2. 拦截源/目标嵌套重叠
    nested = strm_dir / "sub"
    nested.mkdir(parents=True, exist_ok=True)
    r4 = client.post(
        "/api/dl302/strm/migrate/preview",
        json={"mode": "import_metadata", "source_dir": str(strm_dir), "target_dir": str(nested)},
    )
    assert r4.status_code == 400 and r4.json()["code"] == "STRM_MIGRATE_DIR_OVERLAP"

    # 3. 拦截恶意回滚 ZIP Slip（穿越 ../evil.strm 绝不被写出目标目录外）
    backups_dir = data_dir / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    evil_zip = backups_dir / "strm-platform-migrate-20261207-080000-abcd.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escaped.strm", "http://evil.invalid/x")
        zf.writestr("ok.strm", "http://good.invalid/ok")
    rb = client.post(
        "/api/dl302/strm/migrate/rollback",
        json={"backup_filename": evil_zip.name, "target_dir": str(strm_dir)},
    )
    assert rb.status_code == 200, rb.text
    assert rb.json()["restored"] == 1
    assert rb.json()["skipped"] == 1
    assert not (allowed_root / "escaped.strm").exists()
    assert (strm_dir / "ok.strm").read_text(encoding="utf-8") == "http://good.invalid/ok"
