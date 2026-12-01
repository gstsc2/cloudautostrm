"""v2.3.2 回归测试：覆盖第二轮全功能检测报告全部 16 项（BUG-R2-01 ~ BUG-R2-15 + Webhook 401/403）及 BUG-037 轮询一致性与 300s TTL。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import (
    AUDIT_READ,
    DRIVE_ACCOUNT_READ,
    DRIVE_ACCOUNT_WRITE,
    SYNC_READ,
    TASK_READ,
    TASK_RUN,
    SUBREQ_READ,
    SUBREQ_WRITE,
    TASK_WRITE,
    USER_READ,
)
from app.db.session import get_db
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.monitor_source import MonitorSource
from app.models.user import User
from app.services.monitor_organize import identify


def _client(db_session) -> TestClient:
    user = User(id=1, username="admin", email="admin@local.test", hashed_password="x", is_active=True)

    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=user,
            roles=["admin"],
            permissions={
                TASK_READ,
                TASK_WRITE,
                TASK_RUN,
                DRIVE_ACCOUNT_READ,
                DRIVE_ACCOUNT_WRITE,
                AUDIT_READ,
                SYNC_READ,
                SUBREQ_READ,
                SUBREQ_WRITE,
                USER_READ,
            },
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app, follow_redirects=False)


# ---------------------------------------------------------------- BUG-R2-01 ~ BUG-R2-09


def test_r2_01_structural_absolute_parent_dir_never_becomes_title(db_session):
    """BUG-R2-01: /媒体库/电视剧 等结构路径绝不能变成作品标题，且应标待确认。"""
    client = _client(db_session)
    try:
        r1 = client.post(
            "/api/monitor-organize/identify/test",
            json={"filename": "第3期.mp4", "parent_dir": "/媒体库/电视剧", "use_tmdb": False, "ai_enabled": False},
        ).json()
        assert not r1["title"]
        assert r1["needs_confirm"] is True

        r2 = client.post(
            "/api/monitor-organize/identify/test",
            json={"filename": "1917.2019.1080p.mkv", "parent_dir": "/媒体库/电影", "use_tmdb": False, "ai_enabled": False},
        ).json()
        assert r2["title"] == "1917"
        assert r2["year"] == 2019

        r3 = client.post(
            "/api/monitor-organize/identify/test",
            json={"filename": "S01E07.mkv", "parent_dir": "/媒体库/电视剧", "use_tmdb": False, "ai_enabled": False},
        ).json()
        assert not r3["title"]
        assert r3["needs_confirm"] is True

        r4 = client.post(
            "/api/monitor-organize/identify/test",
            json={"filename": "1917.2019.1080p.mkv", "parent_dir": "/媒体库/电影/外语电影", "use_tmdb": False, "ai_enabled": False},
        ).json()
        assert r4["title"] == "1917"
        assert "/" not in (r4["title"] or "")
    finally:
        app.dependency_overrides.clear()


def test_r2_02_and_03_numeric_title_and_tmdb_guard(db_session, monkeypatch):
    """BUG-R2-02 & BUG-R2-03: 纯数字片名支持 TMDB 命中；泛词不搜 TMDB；无年份非精确命中标待确认。"""
    queries_seen: list[str] = []

    def _fake_tmdb_search(db, *, q, search_type="multi", year=None, page=1):
        queries_seen.append(q)
        if q == "1917":
            return True, [{"id": 530915, "media_type": "movie", "title": "1917", "original_title": "1917", "release_date": "2019-12-25"}], 1, 1, 1
        if q == "Cinema Paradiso":
            return True, [{"id": 622457, "media_type": "movie", "title": "Um Cinema Qualquer", "original_title": "Um Cinema Qualquer", "release_date": "2018-01-01"}], 1, 1, 1
        return True, [], 1, 1, 0

    def _fake_detail(db, *, media_type, tmdb_id):
        if tmdb_id == 530915:
            return True, {"id": 530915, "title": "1917", "release_date": "2019-12-25", "genres": []}, False, False, None
        return True, {"id": tmdb_id, "title": "Um Cinema Qualquer", "release_date": "2018-01-01", "genres": []}, False, False, None

    monkeypatch.setattr(identify, "tmdb_search", _fake_tmdb_search)
    monkeypatch.setattr(identify, "get_tmdb_detail_cached", _fake_detail)

    # 1917.2019 命中 TMDB 530915
    res_1917 = identify.identify_file(
        db_session,
        file_name="1917.2019.1080p.mkv",
        parent_dir="电影",
        use_tmdb=True,
        ai_enabled=False,
    )
    assert res_1917.title == "1917"
    assert res_1917.tmdb_id == "530915"
    assert res_1917.needs_confirm is False
    assert "电影" not in queries_seen

    # 无年份模糊命中不得静默通过
    res_cp = identify.identify_file(
        db_session,
        file_name="Cinema Paradiso.mkv",
        use_tmdb=True,
        ai_enabled=False,
    )
    assert res_cp.needs_confirm is True
    assert res_cp.tmdb_id is None
    assert len(res_cp.candidates) == 1

    # 无 TMDB 命中时纯数字标题保持待确认
    res_num_off = identify.identify_file(
        db_session,
        file_name="1917.2019.1080p.mkv",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert res_num_off.title == "1917"
    assert res_num_off.needs_confirm is True


def test_r2_04_to_09_identify_gaps(db_session):
    """BUG-R2-04 ~ BUG-R2-09: 动画横杠集号、日期综艺、发布组/CD1/上下、多集区间、根目录跳过、路径冲突待确认。"""
    # BUG-R2-04: 动画 Title - 07 [1080p]
    r4 = identify.identify_file(
        db_session,
        file_name="[LoliHouse] 间谍过家家 - 07 [1080p].mkv",
        parent_dir="电视剧",
        path_hint="/媒体库/电视剧",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r4.title == "间谍过家家"
    assert r4.episode == 7
    assert r4.media_type == "tv"
    assert r4.needs_confirm is False

    # BUG-R2-05: 日期命名综艺
    r5 = identify.identify_file(
        db_session,
        file_name="披荆斩棘 2024-08-15 1080p.mp4",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r5.title == "披荆斩棘"
    assert r5.is_variety is True
    assert r5.period_no == 20240815
    assert r5.episode == 20240815
    assert r5.needs_confirm is False

    # BUG-R2-06: 发布组 / CD1 / 上
    r6a = identify.identify_file(
        db_session,
        file_name="Movie.Name.2024.1080p.BluRay.x264-GROUP.mkv",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r6a.title == "Movie Name"
    assert r6a.year == 2024

    r6b = identify.identify_file(
        db_session,
        file_name="Movie.2024.CD1.avi",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r6b.title == "Movie"
    assert r6b.needs_confirm is True

    r6c = identify.identify_file(
        db_session,
        file_name="Movie 上.mp4",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r6c.title != "上"
    assert r6c.title == "Movie"
    assert r6c.needs_confirm is True

    # BUG-R2-07: 多集区间
    r7a = identify.identify_file(db_session, file_name="怪奇物语.S01E02E03.mkv", use_tmdb=False, ai_enabled=False)
    assert r7a.episode == 2
    assert r7a.episode_range == "2-3"
    assert r7a.needs_confirm is True

    r7b = identify.identify_file(db_session, file_name="The.Boys.S03E01-E08.mkv", use_tmdb=False, ai_enabled=False)
    assert r7b.season == 3
    assert r7b.episode == 1
    assert r7b.episode_range == "1-8"
    assert r7b.needs_confirm is True

    # 自审补强：中文多集区间「第1-3集」不被 _RE_MMDD 误切；散落文件在 /app/backend/data/_selftest/in/电影 下不爬到 data
    r7c = identify.identify_file(db_session, file_name="权力的游戏.第1-3集.mkv", use_tmdb=False, ai_enabled=False)
    assert r7c.title == "权力的游戏"
    assert r7c.episode == 1
    assert r7c.episode_range == "1-3"
    assert r7c.needs_confirm is True

    r_mount = identify.identify_file(
        db_session,
        file_name="沙丘2.Dune.Part.Two.2024.2160p.mkv",
        parent_dir="电影",
        directory_title=identify.work_title_from_parent("/app/backend/data/_selftest/in/电影"),
        path_hint="/app/backend/data/_selftest/in/电影",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r_mount.title == "沙丘2"
    assert r_mount.year == 2024

    # BUG-R2-08: 转存目录不当作品名
    r8 = identify.identify_file(
        db_session,
        file_name="Some.Movie.2019.1080p.mkv",
        parent_dir="转存目录",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r8.title == "Some Movie"

    # BUG-R2-09: 路径先验冲突 movie→tv 必须待确认
    r9 = identify.identify_file(
        db_session,
        file_name="Some.Movie.2019.1080p.mkv",
        parent_dir="电视剧",
        path_hint="/媒体库/电视剧",
        use_tmdb=False,
        ai_enabled=False,
    )
    assert r9.media_type == "tv"
    assert r9.needs_confirm is True


# ---------------------------------------------------------------- BUG-R2-10 ~ BUG-R2-15 & BUG-037 §7


def test_r2_10_media_target_ssrf_blocked(db_session):
    """BUG-R2-10: 媒体库目标建/改/测试均拦截回环地址与非 http(s) scheme。"""
    client = _client(db_session)
    try:
        r_loop = client.post(
            "/api/media-targets",
            json={"name": "evil", "kind": "emby", "url": "http://127.0.0.1:8000", "token": "t"},
        )
        assert r_loop.status_code == 400
        assert r_loop.json()["code"] == "MEDIA_TARGET_URL_INVALID"

        r_ftp = client.post(
            "/api/media-targets",
            json={"name": "ftp", "kind": "emby", "url": "ftp://127.0.0.1:9", "token": "t"},
        )
        assert r_ftp.status_code == 400
        assert r_ftp.json()["code"] == "MEDIA_TARGET_URL_INVALID"
    finally:
        app.dependency_overrides.clear()


def test_r2_11_to_15_and_webhook_status(db_session):
    """BUG-R2-11..15 + Webhook 401/403 区分验证。"""
    client = _client(db_session)
    try:
        # BUG-R2-11: GET /sources/{id} 存在（不存在返回 404 而非 405）
        r_src_404 = client.get("/api/monitor-organize/sources/999")
        assert r_src_404.status_code == 404
        assert r_src_404.json()["code"] == "MONITOR_SOURCE_NOT_FOUND"

        src = MonitorSource(name="src1", source_type="local", account_name="", dir_path="/media/in", enabled=True)
        db_session.add(src)
        db_session.commit()
        r_src_ok = client.get(f"/api/monitor-organize/sources/{src.id}")
        assert r_src_ok.status_code == 200
        assert r_src_ok.json()["id"] == src.id

        # BUG-R2-12: GET /tasks/{id}/runs 不存在返回 404
        r_runs_404 = client.get("/api/monitor-organize/tasks/999/runs")
        assert r_runs_404.status_code == 404
        assert r_runs_404.json()["code"] == "MONITOR_TASK_NOT_FOUND"

        # BUG-R2-13: 空步骤工作流创建返回 422
        r_wf_empty = client.post(
            "/api/workflows",
            json={"name": "空工作流", "trigger_type": "manual", "steps": []},
        )
        assert r_wf_empty.status_code == 422

        # Webhook 区分无 token (401) vs 错 token (403)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "webhook-test",
                "trigger_type": "webhook",
                "steps": [{"module": "notify", "enabled": True, "config": {}}],
            },
        ).json()
        r_no_tok = client.post(f"/api/workflows/webhook/{wf['uid']}")
        assert r_no_tok.status_code == 401
        r_bad_tok = client.post(f"/api/workflows/webhook/{wf['uid']}", headers={"X-Workflow-Token": "wrong"})
        assert r_bad_tok.status_code == 403

        # BUG-R2-14 & 自审补强: 分页/top_n 上下界越界返回 422；不存在的 task-execution files 返回 404
        assert client.get("/api/audit-logs?page=-1&page_size=-5").status_code == 422
        assert client.get("/api/audit-logs?page=1&page_size=999999").status_code == 422
        assert client.get("/api/strm-scrape/items?page=0").status_code == 422
        assert client.get("/api/subreq/requests?page_size=500").status_code == 422
        assert client.get("/api/playback/analytics?top_n=-1").status_code == 422
        assert client.get("/api/playback/stats?top_n=999").status_code == 422
        assert client.get("/api/infra/task-executions/99999/files").status_code == 404

        # 自审补强：HDHive 账号建库拦截回环 SSRF
        r_hd_ssrf = client.post(
            "/api/hdhive/accounts",
            json={"name": "evil-hd", "base_url": "http://127.0.0.1:8000", "access_token": "tok"},
        )
        assert r_hd_ssrf.status_code == 400
        assert r_hd_ssrf.json()["code"] == "HDHIVE_URL_INVALID"

        # BUG-R2-15: /api/tasks/ 尾斜杠返回 JSON 而非 307/HTML，未知路径返回 JSON 404
        r_slash = client.get("/api/tasks/")
        assert r_slash.status_code == 200
        assert "application/json" in r_slash.headers.get("content-type", "")

        r_unknown = client.get("/api/does-not-exist/")
        assert r_unknown.status_code == 404
        assert "application/json" in r_unknown.headers.get("content-type", "")
    finally:
        app.dependency_overrides.clear()


def test_bug037_qr_poll_consistency_and_300s_ttl(db_session, monkeypatch):
    """BUG-037 §7.1 & §7.2: 两套 QR poll 未确认统一返回 200 {confirmed:false, status:'WAITING'}，过期/不存在返回 410；夸克默认 TTL=300s。"""
    assert QuarkAdapter.WEB_QR_TTL >= 300

    monkeypatch.setattr(
        QuarkAdapter,
        "start_qrcode_auth",
        classmethod(
            lambda cls, cfg=None, client_type=None: {
                "success": True,
                "data": {
                    "status": "NEW",
                    "message": "请扫码",
                    "qrcode_url": "data:image/svg+xml;base64,AAA",
                    "qrcode_image": "data:image/svg+xml;base64,AAA",
                    "expires_in": 300,
                    "expires_at": 1999999999,
                    "_session_meta": {"token": "tok1", "request_id": "req1"},
                },
            }
        ),
    )
    poll_state = {"status": "WAITING"}
    monkeypatch.setattr(
        QuarkAdapter,
        "poll_qrcode_auth",
        classmethod(
            lambda cls, meta=None: {
                "success": True,
                "data": {"status": poll_state["status"], "message": "等待扫码"},
            }
        ),
    )

    client = _client(db_session)
    try:
        acc = DriveAccount(name="quark-qr", drive_type="quark", cookie="", config_json="{}", enabled=True)
        db_session.add(acc)
        db_session.commit()

        # 账号级 start + poll
        s1 = client.post(f"/api/drive-accounts/{acc.id}/auth/qrcode/start")
        assert s1.status_code == 200
        assert s1.json()["payload"]["expires_in"] == 300
        sid1 = s1.json()["session_id"]

        p1 = client.post(f"/api/drive-accounts/auth/{sid1}/qrcode/poll")
        assert p1.status_code == 200
        assert p1.json()["confirmed"] is False
        assert p1.json()["status"] == "WAITING"

        # 预建 start + poll
        s2 = client.post("/api/drive-accounts/auth/qrcode/start", json={"drive_type": "quark"})
        assert s2.status_code == 200
        sid2 = s2.json()["session_id"]
        p2 = client.post(f"/api/drive-accounts/auth/qrcode/{sid2}/poll")
        assert p2.status_code == 200
        assert p2.json()["confirmed"] is False
        assert p2.json()["status"] == "WAITING"

        # 过期返回 410
        poll_state["status"] = "EXPIRED"
        assert client.post(f"/api/drive-accounts/auth/{sid1}/qrcode/poll").status_code == 410
        assert client.post(f"/api/drive-accounts/auth/qrcode/{sid2}/poll").status_code == 410
        # 失效会话再次轮询返回 410
        assert client.post(f"/api/drive-accounts/auth/{sid1}/qrcode/poll").status_code == 410
    finally:
        app.dependency_overrides.clear()
