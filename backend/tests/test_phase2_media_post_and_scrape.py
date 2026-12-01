"""第 2 阶段测试：飞牛完整协议 / Emby 远端库列表与多库局部刷新 / 完整 NFO（演员+海报） / 独立 STRM 刮削器。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.main import app as fastapi_app
from app.models.media_post import ExternalMediaTarget
from app.services.media_post import nfo as nfo_service
from app.services.media_post import refresh as refresh_service
from app.services.strm_scrape import scraper


def _make_client(db_session):
    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="tester", is_active=True),
            roles={"admin"},
            permissions={TASK_READ, TASK_WRITE, TASK_RUN},
        )

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = _override_user
    return TestClient(fastapi_app)


def test_full_nfo_renders_actors_directors_and_artwork(tmp_path, monkeypatch):
    details = {
        "id": 10191,
        "title": "驯龙高手",
        "original_title": "How to Train Your Dragon",
        "release_date": "2010-03-26",
        "tagline": "One adventure will change two worlds",
        "overview": "维京少年与夜煞的冒险",
        "vote_average": 7.8,
        "runtime": 98,
        "poster_path": "/poster123.jpg",
        "backdrop_path": "/bg456.jpg",
        "genres": [{"id": 16, "name": "动画"}],
        "production_companies": [{"name": "DreamWorks"}],
        "credits": {
            "cast": [{"name": "Jay Baruchel", "character": "Hiccup", "profile_path": "/p1.jpg"}],
            "crew": [{"name": "Dean DeBlois", "job": "Director"}],
        },
    }
    xml_text = nfo_service.render_movie_nfo(SimpleNamespace(tmdb_id=10191), details).decode("utf-8")
    assert "<director>Dean DeBlois</director>" in xml_text
    assert "<name>Jay Baruchel</name>" in xml_text
    assert "<role>Hiccup</role>" in xml_text
    assert "<studio>DreamWorks</studio>" in xml_text
    assert "poster123.jpg" in xml_text
    assert "<fanart>" in xml_text

    # 测试海报/背景图下载（mock requests.get）
    class _FakeResp:
        content = b"\xff\xd8\xff\xe0FAKEJPEG"
        def raise_for_status(self):
            return None

    monkeypatch.setattr(nfo_service.requests, "get", lambda url, timeout=12, **kwargs: _FakeResp())
    img_stats = nfo_service.download_artwork_for_dir(tmp_path / "m", details)
    assert img_stats["downloaded"] == 2
    assert (tmp_path / "m" / "poster.jpg").exists()
    assert (tmp_path / "m" / "fanart.jpg").exists()


def test_media_targets_fnv_v2_creds_masking_and_remote_libraries(db_session, monkeypatch):
    client = _make_client(db_session)
    try:
        # 1) 创建带飞牛完整凭据的目标：敏感字段响应一律脱敏为 ***
        create_resp = client.post(
            "/api/media-targets",
            json={
                "name": "飞牛主库",
                "kind": "fnv",
                "url": "http://192.168.1.10:5666",
                "username": "fnvuser",
                "password": "secret-password",
                "secret": "my-secret",
                "api_key": "my-api-key",
                "library_id_or_path": "guid-1",
                "path_prefix": "/vol1/media",
                "extra_config": {"remove_useless_wait": 120},
            },
        )
        assert create_resp.status_code == 200, create_resp.text
        body = create_resp.json()
        assert body["username"] == "fnvuser"
        assert body["password"] == "***"
        assert body["secret"] == "***"
        assert body["api_key"] == "***"
        assert body["extra_config"]["remove_useless_wait"] == 120

        # 2) PATCH 传 *** 保持原密钥不变
        patch_resp = client.patch(
            f"/api/media-targets/{body['id']}",
            json={"password": "***", "secret": "", "name": "飞牛主库-更新"},
        )
        assert patch_resp.status_code == 200
        row = db_session.get(ExternalMediaTarget, body["id"])
        assert row.password == "secret-password"
        assert row.secret == "my-secret"

        # 3) Emby 远端媒体库列表拉取（mock requests.get）
        emby_resp = client.post(
            "/api/media-targets",
            json={
                "name": "Emby 测试",
                "kind": "emby",
                "url": "http://192.168.1.10:8096",
                "token": "emby-tok",
                "library_id_or_path": "4,7",
            },
        )
        assert emby_resp.status_code == 200
        emby_id = emby_resp.json()["id"]

        class _FakeEmbyResp:
            status_code = 200
            def raise_for_status(self):
                return None
            def json(self):
                return [
                    {"ItemId": "4", "Name": "电影", "CollectionType": "movies", "Locations": ["/media/movies"]},
                    {"ItemId": "7", "Name": "剧集", "CollectionType": "tvshows", "Locations": ["/media/tv"]},
                ]

        monkeypatch.setattr(refresh_service.requests, "get", lambda *a, **kw: _FakeEmbyResp())
        libs_resp = client.get(f"/api/media-targets/{emby_id}/remote-libraries")
        assert libs_resp.status_code == 200, libs_resp.text
        libs = libs_resp.json()
        assert libs["ok"] is True
        assert [x["id"] for x in libs["libraries"]] == ["4", "7"]
    finally:
        fastapi_app.dependency_overrides.clear()


def test_strm_scraper_end_to_end_index_scrape_rematch_orphans(db_session, tmp_path, monkeypatch):
    strm_root = tmp_path / "strm"
    movie_dir = strm_root / "电影" / "驯龙高手 (2010)"
    tv_dir = strm_root / "电视剧" / "怪奇物语" / "Season 01"
    orphan_dir = strm_root / "已删除影片"
    movie_dir.mkdir(parents=True)
    tv_dir.mkdir(parents=True)
    orphan_dir.mkdir(parents=True)

    (movie_dir / "驯龙高手.2010.strm").write_text("http://127.0.0.1:5116/dl/1", encoding="utf-8")
    (tv_dir / "怪奇物语.S01E01.strm").write_text("http://127.0.0.1:5116/dl/2", encoding="utf-8")
    # 孤立元数据文件
    (orphan_dir / "movie.nfo").write_text("<movie/>", encoding="utf-8")
    (tv_dir / "怪奇物语.S01E99.nfo").write_text("<episodedetails/>", encoding="utf-8")

    monkeypatch.setattr(scraper, "resolve_strm_root", lambda db, strm_root=None: Path(strm_root) if strm_root else tmp_path / "strm")

    fake_movie_details = {
        "id": 10191,
        "title": "驯龙高手",
        "release_date": "2010-03-26",
        "overview": "驯龙简介",
        "poster_path": "/p_movie.jpg",
        "genres": [{"name": "动画"}],
        "credits": {"cast": [{"name": "Jay", "character": "Hiccup"}], "crew": []},
    }
    fake_tv_details = {
        "id": 66732,
        "name": "怪奇物语",
        "first_air_date": "2016-07-15",
        "overview": "霍金斯小镇",
        "poster_path": "/p_tv.jpg",
        "seasons_full": [
            {"season_number": 1, "episodes": [{"episode_number": 1, "name": "第一集", "air_date": "2016-07-15"}]}
        ],
    }

    def _fake_tmdb(db, *, media_type, tmdb_id, **kw):
        if media_type == "movie":
            return True, fake_movie_details, [], [], None
        return True, fake_tv_details, [], [], None

    monkeypatch.setattr(scraper, "get_tmdb_detail_cached", _fake_tmdb)

    client = _make_client(db_session)
    try:
        # 1) 刷新索引
        idx = client.post("/api/strm-scrape/refresh-index")
        assert idx.status_code == 200, idx.text
        assert idx.json()["total"] == 2
        assert idx.json()["added"] == 2

        # 2) 列表 & 目录列表
        items_resp = client.get("/api/strm-scrape/items")
        assert items_resp.status_code == 200
        items = items_resp.json()["items"]
        assert len(items) == 2

        dirs_resp = client.get("/api/strm-scrape/dirs")
        assert dirs_resp.status_code == 200
        assert {d["dir"] for d in dirs_resp.json()} == {"电影", "电视剧"}

        # 3) 手动重匹配 + 锁定 + 立即写 NFO（不下载外网图片）
        movie_item = next(it for it in items if it["file_name"] == "驯龙高手.2010.strm")
        tv_item = next(it for it in items if it["file_name"] == "怪奇物语.S01E01.strm")

        rm1 = client.post(
            f"/api/strm-scrape/items/{movie_item['id']}/rematch",
            json={"media_type": "movie", "tmdb_id": 10191, "lock": True, "rescrape": True, "download_images": False},
        )
        assert rm1.status_code == 200, rm1.text
        assert rm1.json()["status"] == "scraped"
        assert rm1.json()["locked"] is True
        assert (movie_dir / "movie.nfo").exists()
        assert "<name>Jay</name>" in (movie_dir / "movie.nfo").read_text(encoding="utf-8")

        rm2 = client.post(
            f"/api/strm-scrape/items/{tv_item['id']}/rematch",
            json={"media_type": "tv", "tmdb_id": 66732, "season": 1, "episode": 1, "lock": True, "rescrape": True, "download_images": False},
        )
        assert rm2.status_code == 200, rm2.text
        assert (tv_dir.parent / "tvshow.nfo").exists()
        assert (tv_dir / "怪奇物语.S01E01.nfo").exists()

        # 4) 扫描并清理孤立元数据（应检出 orphan_dir/movie.nfo 和 S01E99.nfo，保留有效 NFO）
        orphans_resp = client.get("/api/strm-scrape/orphans")
        assert orphans_resp.status_code == 200
        orphan_paths = {o["rel_path"] for o in orphans_resp.json()}
        assert "已删除影片/movie.nfo" in orphan_paths
        assert "电视剧/怪奇物语/Season 01/怪奇物语.S01E99.nfo" in orphan_paths

        clean_resp = client.post("/api/strm-scrape/orphans/clean", json={})
        assert clean_resp.status_code == 200
        assert clean_resp.json()["deleted"] == 2
        assert not (orphan_dir / "movie.nfo").exists()
        assert not (tv_dir / "怪奇物语.S01E99.nfo").exists()
        # 有效的 NFO 完好无损
        assert (movie_dir / "movie.nfo").exists()
        assert (tv_dir / "怪奇物语.S01E01.nfo").exists()
    finally:
        fastapi_app.dependency_overrides.clear()
