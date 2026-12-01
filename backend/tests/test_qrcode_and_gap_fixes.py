"""覆盖：离线二维码编码、115/天翼/阿里扫码与预扫码接口、播放趋势与热点、豆瓣想看/片单、工作流多层防呆规则。"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import pytest
import requests

from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.extensions.adapters.aliyun_adapter import AliyunAdapter
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.main import app
from app.models.subscriptions import DoubanSubscription, DoubanSubscriptionItem
from app.models.workflow import Workflow
from app.services import playback_records
from app.services import subscriptions as sub_service
from app.services.workflows import engine as wf_engine
from app.utils.qrcode_svg import encode_qrcode_matrix, render_qrcode_data_uri, render_qrcode_svg


def _make_client(db_session) -> TestClient:
    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="admin", is_active=True),
            roles={"admin"},
            permissions={DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_WRITE},
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


# ---------------------------------------------------------------- 1. 离线 QR 编码器


def test_offline_qrcode_svg_encoder():
    short_uri = render_qrcode_data_uri("https://115.com/scan/dg-test-123456")
    assert short_uri.startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(short_uri.split(",", 1)[1]).decode("utf-8")
    assert svg.startswith("<svg ") and "</svg>" in svg

    # 长文本（触发 Version >= 7，含 18-bit 版本信息）
    long_url = "https://passport.aliyundrive.com/newlogin/qrcode/confirm.do?token=" + "a" * 160
    mat = encode_qrcode_matrix(long_url)
    size = len(mat)
    assert size >= 45  # Version 7 = 45x45
    # 左上角 7x7 定位符中心 3x3 必为黑块
    for r in range(2, 5):
        for c in range(2, 5):
            assert mat[r][c] == 1
    assert render_qrcode_svg(long_url).startswith("<svg ")


# ---------------------------------------------------------------- 2. 阿里/115/天翼扫码登录 + 预扫码 API


def test_aliyun_qrcode_uses_local_svg():
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "content": {"data": {"t": "111", "ck": "ccc", "codeContent": "https://alipan.com/qr/xyz"}}
    }
    with patch("app.extensions.adapters.aliyun_adapter.requests.get", return_value=fake_resp):
        res = AliyunAdapter.generate_qrcode()
    assert res["success"] is True
    assert res["data"]["qrCodeImage"].startswith("data:image/svg+xml;base64,")
    assert "qrserver.com" not in res["data"]["qrCodeUrl"]


def test_115_qrcode_start_poll_and_precreate_api(db_session):
    token_resp = MagicMock()
    token_resp.json.return_value = {
        "state": 1,
        "data": {"uid": "u115", "time": 1700000000, "sign": "sig115", "qrcode": "https://115.com/scan/dg-u115"},
    }
    status_wait = MagicMock()
    status_wait.json.return_value = {"state": 1, "data": {"status": 1}}
    status_ok = MagicMock()
    status_ok.json.return_value = {"state": 1, "data": {"status": 2}}
    login_ok = MagicMock()
    login_ok.json.return_value = {
        "state": 1,
        "data": {"cookie": {"UID": "123_A1", "CID": "cid99", "SEID": "seid88", "KID": "kid77"}},
    }

    client = _make_client(db_session)
    try:
        with patch("app.extensions.adapters.cloud115_adapter.requests.get", return_value=token_resp):
            r1 = client.post(
                "/api/drive-accounts/auth/qrcode/start",
                json={"drive_type": "115", "client_type": "tv"},
            )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["payload"]["qrcode_image"].startswith("data:image/svg+xml;base64,")
        assert body1["payload"]["client_type"] == "tv"
        sid = body1["session_id"]

        # 第一次轮询：已扫码等待确认
        with patch("app.extensions.adapters.cloud115_adapter.requests.get", return_value=status_wait):
            r2 = client.post(f"/api/drive-accounts/auth/qrcode/{sid}/poll")
        assert r2.status_code == 200
        assert r2.json()["confirmed"] is False
        assert r2.json()["status"] == "SCANED"

        # 第二次轮询：已确认并返回完整 Cookie
        with (
            patch("app.extensions.adapters.cloud115_adapter.requests.get", return_value=status_ok),
            patch("app.extensions.adapters.cloud115_adapter.requests.post", return_value=login_ok),
        ):
            r3 = client.post(f"/api/drive-accounts/auth/qrcode/{sid}/poll")
        assert r3.status_code == 200, r3.text
        b3 = r3.json()
        assert b3["confirmed"] is True
        assert "UID=123_A1" in b3["config_patch"]["cookie"]
        assert "SEID=seid88" in b3["config_patch"]["cookie"]
    finally:
        app.dependency_overrides.clear()


def test_cloud189_qrcode_start_and_poll():
    fake_session = requests.Session()
    fake_session.cookies.set("SSON", "sson_token_xyz", domain=".189.cn")
    fake_session.cookies.set("COOKIE_LOGIN_USER", "clu_123", domain="cloud.189.cn")

    # 模拟 start_qrcode_auth
    fake_img = SimpleNamespace(content=b"\x89PNG\r\n\x1a\nFAKEPNG")
    with (
        patch.object(
            Cloud189Adapter,
            "_get_login_url_params",
            return_value={"lt": "LT1", "reqId": "REQ1", "appKey": "cloud", "returnUrl": "https://cloud.189.cn/main.action", "paramId": "P1"},
        ),
        patch.object(
            Cloud189Adapter,
            "_request_json",
            return_value={"result": 0, "uuid": "u189", "encryuuid": "enc189", "encodeuuid": "e189"},
        ),
        patch.object(Cloud189Adapter, "_request", return_value=fake_img),
    ):
        started = Cloud189Adapter.start_qrcode_auth()
    assert started["success"] is True
    assert started["data"]["qrcode_image"].startswith("data:image/png;base64,")

    # 模拟 poll_qrcode_auth：等待 -> 确认
    meta = dict(started["data"]["_session_meta"])
    meta["session"] = fake_session
    wait_resp = MagicMock()
    wait_resp.json.return_value = {"status": -11002}
    ok_resp = MagicMock()
    ok_resp.json.return_value = {"status": 0, "redirectUrl": "https://cloud.189.cn/cb"}

    with patch.object(fake_session, "post", return_value=wait_resp):
        p1 = Cloud189Adapter.poll_qrcode_auth(meta)
    assert p1["success"] is True and p1["data"]["status"] == "SCANED"

    with (
        patch.object(fake_session, "post", return_value=ok_resp),
        patch.object(fake_session, "get", return_value=MagicMock()),
    ):
        p2 = Cloud189Adapter.poll_qrcode_auth(meta)
    assert p2["success"] is True
    assert p2["data"]["status"] == "CONFIRMED"
    assert p2["data"]["config_patch"]["ssoncookie"] == "sson_token_xyz"
    assert p2["data"]["config_patch"]["cookiejar"]


# ---------------------------------------------------------------- 3. #5 播放遥测：趋势 + 热点 + 客户端分布


def test_playback_stats_trend_and_hot_items(db_session):
    for i in range(3):
        playback_records.create_playback_record(
            db_session,
            {
                "route": "/dl/302",
                "media_title": "三体 S01E01",
                "file_path": "/媒体库/电视剧/三体/S01E01.mkv",
                "cache_hit": i < 2,
                "seed_source_drive": "quark",
                "user_agent": "Infuse-Direct/7.7",
                "status_code": 302,
                "total_ms": 40 + i * 10,
            },
        )
    playback_records.create_playback_record(
        db_session,
        {
            "route": "/dl/302",
            "media_title": "奥本海默",
            "file_path": "/媒体库/电影/奥本海默.mkv",
            "cache_hit": False,
            "seed_source_drive": "115",
            "user_agent": "EmbyServer/4.8",
            "status_code": 502,
            "error_stage": "upstream",
            "total_ms": 120,
        },
    )
    db_session.commit()

    stats = playback_records.get_playback_stats(db_session, hours=24, top_n=5)
    assert stats["total"] == 4
    assert stats["trend_granularity"] == "hour"
    assert len(stats["trend"]) >= 24
    assert sum(p["total"] for p in stats["trend"]) == 4
    assert len(stats["hot_items"]) == 2
    assert stats["hot_items"][0]["title"] == "三体 S01E01"
    assert stats["hot_items"][0]["plays"] == 3
    assert stats["by_client"]["Infuse"] == 3
    assert stats["by_client"]["Emby"] == 1

    # 7天窗口自动切换按天分桶
    stats_7d = playback_records.get_playback_stats(db_session, hours=168, top_n=5)
    assert stats_7d["trend_granularity"] == "day"
    assert len(stats_7d["trend"]) >= 7


# ---------------------------------------------------------------- 4. #6 豆瓣想看 RSS + 豆瓣片单/豆列


def test_douban_user_wish_rss_and_doulist_sync(db_session):
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>User Interests</title>
      <item>
        <title>想看《沙丘2》</title>
        <link>https://movie.douban.com/subject/30181250/</link>
        <description><![CDATA[<img src="https://img.doubanio.com/dune2.jpg" /> 2024 评分: 8.3]]></description>
      </item>
      <item>
        <title>看过《老片》</title>
        <link>https://movie.douban.com/subject/1292052/</link>
        <description><![CDATA[1994]]></description>
      </item>
      <item>
        <title>想读《三体》</title>
        <link>https://book.douban.com/subject/2567698/</link>
        <description><![CDATA[book]]></description>
      </item>
    </channel></rss>"""

    doulist_html = """
    <div class="doulist-item">
      <div class="post"><img src="https://img.doubanio.com/santi.jpg" /></div>
      <div class="title"><a href="https://movie.douban.com/subject/26647087/">三体</a></div>
      <span class="rating_nums">8.7</span>
      <div class="abstract">年份: 2023</div>
    </div>
    """

    sub_wish = DoubanSubscription(name="我的豆瓣想看", main_category="user_wish", sub_category="https://www.douban.com/people/123456/", top_n=20, min_rating=0)
    sub_list = DoubanSubscription(name="科幻片单", main_category="doulist", sub_category="https://www.douban.com/doulist/987654/", top_n=20, min_rating=7.0)
    db_session.add_all([sub_wish, sub_list])
    db_session.commit()

    rss_resp = SimpleNamespace(status_code=200, text=rss_xml)
    dl_api_fail = SimpleNamespace(status_code=403, text="", json=lambda: {})
    dl_html_resp = SimpleNamespace(status_code=200, text=doulist_html)

    with (
        patch("app.services.subscriptions.requests.get", return_value=rss_resp),
        patch("app.services.subscriptions.media_discovery.enrich_douban_items", side_effect=lambda db, main_category, items: ({}, items)),
    ):
        r_wish = sub_service.sync_douban_subscription(db_session, sub_wish)
    assert r_wish["ok"] is True
    assert r_wish["added"] == 1
    wish_items = db_session.query(DoubanSubscriptionItem).filter_by(subscription_id=sub_wish.id).all()
    assert len(wish_items) == 1
    assert wish_items[0].douban_id == "30181250"
    assert wish_items[0].title == "沙丘2"

    with (
        patch("app.services.subscriptions.requests.get", side_effect=[dl_api_fail, dl_html_resp]),
        patch("app.services.subscriptions.media_discovery.enrich_douban_items", side_effect=lambda db, main_category, items: ({}, items)),
    ):
        r_list = sub_service.sync_douban_subscription(db_session, sub_list)
    assert r_list["ok"] is True
    assert r_list["added"] == 1
    list_items = db_session.query(DoubanSubscriptionItem).filter_by(subscription_id=sub_list.id).all()
    assert list_items[0].douban_id == "26647087"
    assert list_items[0].title == "三体"


# ---------------------------------------------------------------- 5. #7 工作流多层防呆规则


def test_workflow_multi_layer_cycle_and_config_guards(db_session):
    # 规则 1：追剧钩子包含追剧任务
    with pytest.raises(ApiError) as e1:
        wf_engine.validate_workflow_spec(
            trigger_type="drama_hook",
            crontab=None,
            timezone_name="Asia/Shanghai",
            on_failure="stop",
            steps=[{"module": "drama_tasks", "enabled": True, "config": {}}],
        )
    assert e1.value.code == "WORKFLOW_HOOK_CYCLE"

    # 规则 2：连续重复步骤拦截
    with pytest.raises(ApiError) as e2:
        wf_engine.validate_workflow_spec(
            trigger_type="manual",
            crontab=None,
            timezone_name="Asia/Shanghai",
            on_failure="stop",
            steps=[
                {"module": "media_refresh", "enabled": True, "config": {}},
                {"module": "media_refresh", "enabled": True, "config": {}},
            ],
        )
    assert e2.value.code == "WORKFLOW_DUPLICATE_CONSECUTIVE_STEP"

    # 规则 3：含网盘步骤的高频 Cron (<5分钟) 拦截
    with pytest.raises(ApiError) as e3:
        wf_engine.validate_workflow_spec(
            trigger_type="cron",
            crontab="* * * * *",
            timezone_name="Asia/Shanghai",
            on_failure="stop",
            steps=[{"module": "drama_tasks", "enabled": True, "config": {}}],
        )
    assert e3.value.code == "WORKFLOW_CRON_TOO_FREQUENT"

    # 规则 4：参数类型校验拦截
    with pytest.raises(ApiError) as e4:
        wf_engine.validate_workflow_spec(
            trigger_type="manual",
            crontab=None,
            timezone_name="Asia/Shanghai",
            on_failure="stop",
            steps=[{"module": "monitor_organize", "enabled": True, "config": {"mode": "invalid_mode"}}],
        )
    assert e4.value.code == "WORKFLOW_STEP_CONFIG_INVALID"

    # 规则 5：通知回调自身 Webhook 拦截
    with pytest.raises(ApiError) as e5:
        wf_engine.validate_workflow_spec(
            trigger_type="webhook",
            crontab=None,
            timezone_name="Asia/Shanghai",
            on_failure="stop",
            steps=[{"module": "notify", "enabled": True, "config": {"title": "http://x/api/workflows/webhook/abc"}}],
        )
    assert e5.value.code == "WORKFLOW_WEBHOOK_SELF_CYCLE"

    # 规则 6：运行时循环重入熔断
    wf = Workflow(
        uid="wf_reentrant_test",
        name="重入测试",
        trigger_type="manual",
        on_failure="stop",
        steps_json="[]",
    )
    db_session.add(wf)
    db_session.commit()
    chain = wf_engine._current_chain()
    chain.append(int(wf.id))
    try:
        with pytest.raises(ApiError) as e6:
            wf_engine.run_workflow(db_session, wf)
        assert e6.value.code == "WORKFLOW_REENTRANT_CYCLE"
    finally:
        chain.clear()


# ---------------------------------------------------------------- 6. D-32 / D-34 扫码轮询短超时、wait=0 缓存与 UC TV 400 修复


def test_d32_cloud115_poll_short_timeout_and_preserves_scaned():
    """D-32: 115 扫码 poll 默认短超时 (<=4s)，且超时不把 SCANED 回退成 NEW。"""
    import requests as _requests

    captured: dict = {}

    def _fake_get(url, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        raise _requests.Timeout("read timed out")

    meta = {"uid": "u115", "time": "1700000000", "sign": "sig115", "client_type": "web"}
    with patch("app.extensions.adapters.cloud115_adapter.requests.get", side_effect=_fake_get):
        r1 = Cloud115Adapter.poll_qrcode_auth(meta)
        assert r1["success"] is True
        assert r1["data"]["status"] == "NEW"
        to = captured["timeout"]
        assert isinstance(to, tuple) and to[1] <= 4.0

        r2 = Cloud115Adapter.poll_qrcode_auth({**meta, "_last_status": "SCANED"})
        assert r2["success"] is True
        assert r2["data"]["status"] == "SCANED"
        assert "确认" in r2["data"]["message"]


def test_d32_qrcode_poll_wait_zero_caches_within_2s(db_session):
    """D-32 方案 B: POST /auth/qrcode/{sid}/poll?wait=0 在 2s 内复用缓存，超过 2s 刷新上游。"""
    from app.services.drive_account_auth_sessions import get_auth_session

    start_ret = {
        "success": True,
        "data": {
            "status": "NEW",
            "message": "请使用 115 App 扫描二维码",
            "qrcode_url": "data:image/svg+xml;base64,QQ==",
            "qrcode_image": "data:image/svg+xml;base64,QQ==",
            "_session_meta": {"uid": "u_d32", "time": "1", "sign": "s", "client_type": "web"},
        },
    }
    call_count = {"n": 0}

    def _fake_poll(meta):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return {"success": True, "data": {"status": "SCANED", "message": "已扫码，请在 115 App 确认登录"}}
        return {
            "success": True,
            "data": {"status": "CONFIRMED", "message": "扫码成功", "cookie": "UID=1; CID=2; SEID=3"},
        }

    client = _make_client(db_session)
    try:
        with (
            patch.object(Cloud115Adapter, "start_qrcode_auth", return_value=start_ret),
            patch.object(Cloud115Adapter, "poll_qrcode_auth", side_effect=_fake_poll),
        ):
            r0 = client.post(
                "/api/drive-accounts/auth/qrcode/start",
                json={"drive_type": "115", "client_type": "web"},
            )
            assert r0.status_code == 200
            sid = r0.json()["session_id"]

            # 第 1 次 poll：穿透到上游 -> SCANED
            p1 = client.post(f"/api/drive-accounts/auth/qrcode/{sid}/poll?wait=0")
            assert p1.status_code == 200
            assert p1.json()["status"] == "SCANED"
            assert call_count["n"] == 1

            # 2s 内立即再次 poll?wait=0：直接返回缓存，不打上游
            p2 = client.post(f"/api/drive-accounts/auth/qrcode/{sid}/poll?wait=0")
            assert p2.status_code == 200
            assert p2.json()["status"] == "SCANED"
            assert call_count["n"] == 1

            # 模拟超过 2s 后再次 poll?wait=0：刷新上游并确认成功
            sess = get_auth_session(sid)
            assert sess is not None
            sess.last_checked_at -= 2.5
            p3 = client.post(f"/api/drive-accounts/auth/qrcode/{sid}/poll?wait=0")
            assert p3.status_code == 200
            assert p3.json()["confirmed"] is True
            assert p3.json()["config_patch"]["cookie"] == "UID=1; CID=2; SEID=3"
            assert call_count["n"] == 2
    finally:
        app.dependency_overrides.clear()


def test_d34_uc_tv_qrcode_poll_http400_unconfirmed_maps_to_waiting():
    """D-34: UC TV /oauth/code 返回 HTTP 400 + errno=11003 时应识别为正常等待扫码，不透出 HTTP 400 报错。"""
    import requests as _requests
    from app.extensions.adapters.uc_adapter import UCAdapter

    fake_resp = MagicMock()
    fake_resp.status_code = 400
    fake_resp.json.return_value = {
        "status": -1,
        "errno": 11003,
        "error_info": "用户未确认授权",
        "req_id": "test_req_id",
    }
    fake_resp.raise_for_status.side_effect = _requests.HTTPError("400 Client Error: Bad Request")

    with patch("app.extensions.adapters.uc_adapter.requests.request", return_value=fake_resp):
        res = UCAdapter.poll_tv_qrcode_auth({"device_id": "dev_uc_1", "query_token": "qt_uc_1"})
    assert res["success"] is True
    assert res["data"]["status"] == "WAITING"
    assert res["data"]["message"] == "等待扫码确认"
    assert "400" not in res["data"]["message"]
