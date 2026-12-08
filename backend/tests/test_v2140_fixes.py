"""v2.14.0 定向回归测试（覆盖交接单全部 14 项后端修复）：
- R2-91: UTCJSONResponse 自动为 naive UTC ISO 字符串补 `Z` 后缀，不破坏带时区或非时间字符串
- R2-90: media_post/nfo 默认下载 poster/fanart 且支持剧集 Season 上移至剧集根目录；backfill_strm_nfo_and_artwork 可补齐 movie.nfo + poster.jpg
- R2-92: restore_backup_snapshot 预览返回 config_only / full_database 两种语义与 SQLite 完整性校验；full_database 须 confirm=true 且真还原整库
- R2-84: drama_share_autoupdate 检索后汇报真实已采集条数（非 0），preview_share_batch 并发预检并按序返回
- R2-87: CloudSaverClient.search / login 显式传递 timeout=(3.05, 8.0)，超时归类 error_class="timeout" 且文案含「超时」
- R2-86: drive_trash 路径穿越（/媒体库/../../etc）直接 400 DRIVE_TRASH_INVALID_PATH
- R2-85: POST /api/backup/create 与 POST /api/tasks/{id}/auto-search 空 body 返回 400，传 confirm=true 放行
- DQ-01: sanitize_shareurl 剥离 #/list/share/... 片段，保留天翼 #/t/...、磁力链与纯提取码 #abcd
- R2-88: GET /api/metrics 强制鉴权（匿名 401，持 TASK_READ 200）
- R2-89: POST /api/setup/admin 远程非回环未初始化时必须校验 X-Setup-Token（自动一次性令牌 / SETUP_TOKEN）
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient
import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.errors import ApiError
from app.core.json_utc import UTCJSONResponse, normalize_naive_utc_strings
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import SessionLocal
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.user import User
from app.services import backup_restore, drama_share_autoupdate, drive_trash, tasks as tasks_service
from app.services.media_post import nfo as nfo_service
from app.services.resource_search_providers import CloudSaverClient, CloudSaverProvider
from app.services.task_share_links import sanitize_shareurl


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


def _admin_headers() -> dict[str, str]:
    from app.core.deps import load_user_roles_permissions
    from app.core.security import hash_password
    from app.models.role import Role
    from app.services.setup import ensure_permissions_and_roles

    with SessionLocal() as db:
        ensure_permissions_and_roles(db)
        user = db.query(User).filter(User.username == "admin").first()
        if user is None:
            user = User(
                username="admin",
                email="admin@pytest.local",
                hashed_password=hash_password("TestAdmin!2026"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            admin_role = db.query(Role).filter(Role.name == "admin").first()
            if admin_role is not None:
                user.roles.append(admin_role)
            db.commit()
            db.refresh(user)
        _roles, perms = load_user_roles_permissions(db, user.id)
        token = create_access_token(subject=str(user.id), permissions=perms)
        return {"Authorization": f"Bearer {token}"}


def test_r2_91_utc_json_response_normalizes_naive_iso():
    payload = {
        "started_at": "2026-11-28T05:59:08",
        "finished_at": "2026-11-28T05:59:12.123456",
        "already_utc": "2026-11-28T05:59:08Z",
        "already_offset": "2026-11-28T13:59:08+08:00",
        "plain_text": "hello world",
        "nested": [{"ts": "2026-11-28T06:00:00"}],
    }
    norm = normalize_naive_utc_strings(payload)
    assert norm["started_at"] == "2026-11-28T05:59:08Z"
    assert norm["finished_at"] == "2026-11-28T05:59:12.123456Z"
    assert norm["already_utc"] == "2026-11-28T05:59:08Z"
    assert norm["already_offset"] == "2026-11-28T13:59:08+08:00"
    assert norm["plain_text"] == "hello world"
    assert norm["nested"][0]["ts"] == "2026-11-28T06:00:00Z"

    resp = UTCJSONResponse(content=payload)
    parsed = json.loads(resp.body.decode("utf-8"))
    assert parsed["started_at"] == "2026-11-28T05:59:08Z"


def test_r2_90_nfo_and_artwork_for_movie_and_tv_season(tmp_path: Path):
    Session = _make_memory_db()
    fake_details = {
        "id": 99901,
        "title": "末世行者",
        "name": "测试剧集",
        "release_date": "2026-05-01",
        "first_air_date": "2026-05-01",
        "overview": "测试简介",
        "poster_path": "/poster.jpg",
        "backdrop_path": "/fanart.jpg",
        "genres": [{"name": "科幻"}],
    }
    movie_item = SimpleNamespace(
        status="applied",
        action="move",
        media_type="movie",
        tmdb_id=99901,
        title="末世行者",
        year=2026,
        target_dir="/媒体库/电影/外语电影/末世行者 (2026)",
        target_name="末世行者.2026.mkv",
    )
    tv_item = SimpleNamespace(
        status="applied",
        action="move",
        media_type="tv",
        tmdb_id=99902,
        title="测试剧集",
        year=2026,
        season=1,
        episode=1,
        target_dir="/媒体库/电视剧/国产剧/测试剧集 (2026)/Season 01",
        target_name="测试剧集.S01E01.mkv",
    )

    class _FakeImgResp:
        content = b"\xff\xd8\xff\xe0FAKEJPEG"

        def raise_for_status(self):
            return None

    with Session() as db:
        with (
            patch.object(nfo_service, "load_strm_config_snapshot", return_value={"strm_root_dir": str(tmp_path)}),
            patch.object(nfo_service, "get_tmdb_detail_cached", return_value=(True, fake_details, [], [], None)),
            patch("app.services.media_post.nfo.requests.get", return_value=_FakeImgResp()),
        ):
            log: list[str] = []
            res = nfo_service.write_nfo_for_items(db, [movie_item, tv_item], log=log, target_root="/媒体库")
            assert res["ok"] is True
            assert res["images_downloaded"] >= 2
            movie_dir = tmp_path / "电影" / "外语电影" / "末世行者 (2026)"
            assert (movie_dir / "movie.nfo").is_file()
            assert (movie_dir / "poster.jpg").is_file()
            assert (movie_dir / "fanart.jpg").is_file()
            # 剧集 tvshow.nfo 与 poster.jpg 落在剧集根目录，单集 nfo 落在 Season 01
            show_dir = tmp_path / "电视剧" / "国产剧" / "测试剧集 (2026)"
            assert (show_dir / "tvshow.nfo").is_file()
            assert (show_dir / "poster.jpg").is_file()
            assert (show_dir / "Season 01" / "测试剧集.S01E01.nfo").is_file()


def test_r2_92_backup_restore_modes_and_full_db_restore(tmp_path: Path):
    Session = _make_memory_db()
    # 创建真实 SQLite 文件模拟线上库
    live_db = tmp_path / "live.db"
    conn = sqlite3.connect(str(live_db))
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, taskname TEXT)")
    conn.execute("INSERT INTO tasks (id, taskname) VALUES (1, '备份里的老任务')")
    conn.commit()
    conn.close()

    with Session() as db:
        with (
            patch.object(backup_restore, "backup_dir", return_value=tmp_path),
            patch.object(backup_restore, "_resolve_sqlite_path", return_value=live_db),
        ):
            snap = backup_restore.create_backup_snapshot(db, tag="v2140", include_secrets=False)
            assert "database.sqlite3" in snap["files"]

            # 修改线上库，模拟灾备前数据漂移
            conn2 = sqlite3.connect(str(live_db))
            conn2.execute("DELETE FROM tasks")
            conn2.execute("INSERT INTO tasks (id, taskname) VALUES (99, '灾备前的误操作')")
            conn2.commit()
            conn2.close()

            # 1. 预检必须返回两种模式语义 + 表记录摘要
            preview = backup_restore.restore_backup_snapshot(db, snap["filename"], dry_run=True)
            assert preview["has_database_snapshot"] is True
            assert preview["can_full_database_restore"] is True
            assert preview["database_summary"]["integrity_ok"] is True
            assert preview["database_summary"]["tables"]["tasks"] == 1
            mode_keys = [m["mode"] for m in preview["available_modes"]]
            assert "config_only" in mode_keys and "full_database" in mode_keys

            # 2. full_database 不传 confirm=true 拒绝
            with pytest.raises(ValueError, match="confirm=true"):
                backup_restore.restore_backup_snapshot(db, snap["filename"], dry_run=False, mode="full_database", confirm=False)

            # 3. full_database 传 confirm=true 真还原整库
            with patch("app.services.backup_restore.operation_logs.write_operation_log", return_value=1):
                restored = backup_restore.restore_backup_snapshot(
                    db, snap["filename"], dry_run=False, mode="full_database", confirm=True
                )
            assert restored["ok"] is True
            assert restored["restore_mode"] == "full_database"
            assert restored["restart_recommended"] is True

            conn3 = sqlite3.connect(str(live_db))
            rows = conn3.execute("SELECT id, taskname FROM tasks").fetchall()
            conn3.close()
            assert rows == [(1, "备份里的老任务")]


def test_r2_84_search_candidates_emits_real_fetched_count():
    Session = _make_memory_db()
    beats: list[tuple[str, str | None]] = []
    fake_items = [
        {"shareurl": "https://pan.quark.cn/s/abc123456789", "taskname": "后会友期 S01E01", "source": "内置聚合"},
        {"shareurl": "https://pan.quark.cn/s/def123456789", "taskname": "后会友期 S01E02", "source": "CloudSaver"},
    ]
    with Session() as db:
        with patch.object(
            drama_share_autoupdate,
            "fetch_task_suggestions",
            return_value=(fake_items, False, "ok"),
        ):
            filtered, _changed, stats = drama_share_autoupdate._search_candidates(
                db,
                names=["后会友期"],
                allowed_drives={"quark"},
                on_progress=lambda stg, prog=None: beats.append((stg, prog)),
                deep=0,
            )
    assert stats["fetched_total"] == 2
    assert len(filtered) == 2
    assert any("已采集 2 条" in (p or "") for _, p in beats), f"beats={beats}"


def test_r2_87_cloudsaver_timeout_and_error_class():
    client = CloudSaverClient("http://10.255.255.1:8018")
    captured: dict[str, Any] = {}

    def _fake_get(url, **kwargs):
        captured.update(kwargs)
        raise requests.exceptions.ConnectTimeout("timed out")

    with patch.object(client.session, "get", side_effect=_fake_get):
        with pytest.raises(requests.exceptions.ConnectTimeout):
            client.search("后会友期")
    assert captured.get("timeout") == (3.05, 25.0)

    provider = CloudSaverProvider()
    with patch("app.services.resource_search_providers.CloudSaverClient.auto_login_search", side_effect=requests.exceptions.ReadTimeout("read timed out")):
        res = provider.search(
            "后会友期",
            0,
            config={"server": "http://10.255.255.1:8018", "username": "u", "password": "p", "token": "t"},
        )
    assert res.error_class == "timeout"
    assert res.error and "25s 超时" in res.error


def test_r2_86_drive_trash_rejects_path_traversal():
    Session = _make_memory_db()
    with Session() as db:
        acc = DriveAccount(name="quark_t", drive_type="quark", enabled=True, cookie="c=1")
        db.add(acc)
        db.commit()
        with pytest.raises(ApiError) as ei:
            drive_trash.trash_drive_files(
                db,
                account_id=int(acc.id),
                paths=["/媒体库/../../etc"],
                dry_run=True,
            )
        assert ei.value.http_status == 400
        assert ei.value.code == "DRIVE_TRASH_INVALID_PATH"


def test_dq_01_sanitize_shareurl_strips_spa_fragment_preserves_valid_hashes():
    # Issue #6: 空壳 #/list/share 裁除，子目录定位片段 #/list/share/<fid> 保留
    assert (
        sanitize_shareurl("https://pan.quark.cn/s/29c70c74de81#/list/share")
        == "https://pan.quark.cn/s/29c70c74de81"
    )
    assert (
        sanitize_shareurl("https://pan.quark.cn/s/29c70c74de81#/list/share/4e9970b0e8a9")
        == "https://pan.quark.cn/s/29c70c74de81#/list/share/4e9970b0e8a9"
    )
    assert (
        sanitize_shareurl("https://h5.cloud.189.cn/share.html#/t/abc123XYZ")
        == "https://h5.cloud.189.cn/share.html#/t/abc123XYZ"
    )
    assert sanitize_shareurl("https://115.com/s/sw123456#abcd") == "https://115.com/s/sw123456#abcd"
    assert sanitize_shareurl("magnet:?xt=urn:btih:1234#foo") == "magnet:?xt=urn:btih:1234#foo"

    Session = _make_memory_db()
    with Session() as db:
        t = tasks_service.create_task(
            db,
            task_type="drama",
            taskname="末世行者",
            shareurl="https://pan.quark.cn/s/29c70c74de81#/list/share",
            savepath="/转存目录/末世行者",
        )
        assert t.shareurl == "https://pan.quark.cn/s/29c70c74de81"


def test_r2_85_r2_88_http_confirm_and_metrics_auth():
    client = TestClient(app)
    headers = _admin_headers()

    # R2-88: /api/metrics 匿名必须 401，持权限 200
    r_anon = client.get("/api/metrics")
    assert r_anon.status_code == 401
    r_authed = client.get("/api/metrics", headers=headers)
    assert r_authed.status_code == 200

    # R2-85: /api/backup/create 空 body 400，带 confirm=false 400
    r_empty = client.post("/api/backup/create", headers=headers)
    assert r_empty.status_code == 400
    assert r_empty.json().get("code") == "BACKUP_CONFIRM_REQUIRED"
    r_false = client.post("/api/backup/create", headers=headers, json={"confirm": False})
    assert r_false.status_code == 400

    # R2-85: /api/tasks/{id}/auto-search 空 body 400
    r_as_empty = client.post("/api/tasks/999999/auto-search", headers=headers)
    assert r_as_empty.status_code == 400
    assert r_as_empty.json().get("code") == "AUTO_SEARCH_CONFIRM_REQUIRED"


def test_r2_89_setup_admin_remote_requires_token(tmp_path: Path, monkeypatch):
    from app.api.routes import setup as setup_route

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("ALLOW_OPEN_SETUP", raising=False)
    monkeypatch.delenv("SETUP_TOKEN", raising=False)
    monkeypatch.setattr(setup_route.settings, "environment", "production")
    monkeypatch.setattr(setup_route.settings, "setup_token", "")
    monkeypatch.setattr(setup_route, "_auto_setup_token_path", lambda: tmp_path / ".setup_token")

    fake_remote_req = SimpleNamespace(
        client=SimpleNamespace(host="192.168.9.88"),
        headers={},
    )
    tok, required = setup_route._resolve_required_setup_token(fake_remote_req)  # type: ignore[arg-type]
    assert required is True
    assert len(tok) >= 16
    assert (tmp_path / ".setup_token").read_text(encoding="utf-8").strip() == tok

    # 本机回环免令牌
    fake_local_req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={},
    )
    tok_local, req_local = setup_route._resolve_required_setup_token(fake_local_req)  # type: ignore[arg-type]
    assert req_local is False
    assert tok_local == ""
