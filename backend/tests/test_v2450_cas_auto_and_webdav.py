"""v2.45.0 专项回归测试：
1. A 方案：CAS 自动化（默认关闭、防抖聚合、低峰时间窗、单轮预算上限、写锁互斥、fast_compute_only 零拉流模式）；
2. B 方案：内置只读 WebDAV（/dav/ 媒体库融合视图、多套只读子账号、目录白名单隔离、IP 防爆破、8 大客户端协议兼容、
   HEAD 200 零上游请求、真 302 Found + 115 UA 透传、FRP 带宽保护拒绝非 302 回退、CAS 302 备源自动提权、Lucky/FRP 配置模板与自检）。
"""

from __future__ import annotations

import base64
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.deps import CurrentUser, get_current_user
from app.db.base import Base
from app.db.session import get_db
from app.main import create_app
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import cas_automation, native_cas, webdav_accounts, webdav_service
from app.services.account_write_coordinator import acquire_account_write
from app.services.dl2_redirect import DirectLink


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _basic_header(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _make_admin_client(db_session):
    app = create_app()

    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="admin", role="admin", is_active=True),
            roles={"admin"},
            permissions={"task:read", "task:write", "user:read"},
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


# ==================== A 方案：CAS 自动化 ====================


def test_cas_auto_config_defaults_and_quiet_window(db_session):
    cfg = cas_automation.load_cas_automation_config(db_session)
    assert cfg["enabled"] is False
    assert cfg["event_trigger_enabled"] is False
    assert cfg["schedule_enabled"] is False
    assert cfg["fast_compute_only"] is True
    assert cfg["max_files_per_run"] == 20
    assert cfg["max_bytes_per_run_gb"] == 50

    tz = ZoneInfo("Asia/Shanghai")
    normal_win = {"quiet_window_enabled": True, "quiet_window_start": "01:00", "quiet_window_end": "06:30"}
    assert cas_automation.is_within_quiet_window(normal_win, datetime(2026, 12, 5, 2, 15, tzinfo=tz)) is True
    assert cas_automation.is_within_quiet_window(normal_win, datetime(2026, 12, 5, 14, 0, tzinfo=tz)) is False

    overnight_win = {"quiet_window_enabled": True, "quiet_window_start": "23:00", "quiet_window_end": "05:30"}
    assert cas_automation.is_within_quiet_window(overnight_win, datetime(2026, 12, 5, 23, 45, tzinfo=tz)) is True
    assert cas_automation.is_within_quiet_window(overnight_win, datetime(2026, 12, 6, 3, 10, tzinfo=tz)) is True
    assert cas_automation.is_within_quiet_window(overnight_win, datetime(2026, 12, 6, 12, 0, tzinfo=tz)) is False


def test_cas_auto_budget_cap_and_write_lock_avoidance(db_session, tmp_path, monkeypatch):
    cas_root = tmp_path / "cas_root"
    cas_root.mkdir()
    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", lambda create=False: cas_root)

    setting = DL302Setting(
        config_kv=f"CASRootDir=/cas;StrmRootDir={tmp_path}",
    )
    db_session.add(setting)
    from app.services.dl302_settings import DL302_ACCOUNT_STRM_SCAN_PATH_KEY

    acc = DriveAccount(
        name="189主盘",
        drive_type="cloud189",
        cookie="",
        enabled=True,
        config_json=json.dumps({DL302_ACCOUNT_STRM_SCAN_PATH_KEY: "/媒体库"}),
    )
    db_session.add(acc)
    db_session.commit()

    # 插入 3 个视频文件（每个 2 GB），其中第 1 个已存在本地 .cas 清单
    for idx, name in enumerate(("a.mkv", "b.mkv", "c.mkv"), start=1):
        db_session.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="cloud189",
                fid=f"fid-{idx}",
                full_path=f"/媒体库/电影/{name}",
                name=name,
                is_dir=False,
                size=2 * 1024 * 1024 * 1024,
            )
        )
    db_session.commit()

    # 给 a.mkv 写一个合法本地 .cas 清单
    a_cas = native_cas._safe_local_cas_path("/cas", "电影/a.mkv")
    a_cas.parent.mkdir(parents=True, exist_ok=True)
    a_cas.write_text(json.dumps({"sources": [{"drive": "189", "path": "/媒体库/电影/a.mkv"}]}), encoding="utf-8")

    # 1) 预算上限：max_files=1 应只选 1 个（b.mkv），跳过已有的 a.mkv，顺延 c.mkv
    captured: list[dict] = []

    def _fake_submit(db, **kwargs):
        captured.append(kwargs)
        return {"task_id": "cas-test-001", "status": "pending"}

    monkeypatch.setattr(native_cas, "submit_native_cas_task", _fake_submit)
    res = cas_automation.run_cas_automation_for_account(
        db_session,
        account_id=acc.id,
        cfg={
            "enabled": True,
            "fast_compute_only": True,
            "max_files_per_run": 1,
            "max_bytes_per_run_gb": 50,
            "quiet_window_enabled": False,
            "target_account_ids": [99],
        },
        trigger="manual",
    )
    assert res["submitted"] is True
    assert res["selected_files"] == 1
    assert res["already_has_cas"] == 1
    assert res["deferred"] == 1
    assert res["fast_compute_only"] is True
    assert captured[0]["fast_compute_only"] is True
    assert captured[0]["target_account_ids"] == [99]
    assert captured[0]["file_paths"] == ["/媒体库/电影/b.mkv"]

    # 2) 写锁互斥：存在重叠活跃写锁时应跳过而不是撞车
    from app.services.account_write_coordinator import normalize_account_key

    with acquire_account_write(normalize_account_key(acc.name), paths="/媒体库", owner="drama:test"):
        busy_res = cas_automation.run_cas_automation_for_account(
            db_session,
            account_id=acc.id,
            cfg={"enabled": True, "fast_compute_only": True, "max_files_per_run": 10, "max_bytes_per_run_gb": 50},
            trigger="event",
        )
    assert busy_res["submitted"] is False
    assert busy_res["reason"] == "write_lock_busy"


def test_cas_auto_debounce_queue_coalesces_and_api_crud(db_session):
    cas_automation._SHUTTING_DOWN = False
    client = _make_admin_client(db_session)

    r_get = client.get("/api/dl302/cas/automation")
    assert r_get.status_code == 200
    assert r_get.json()["config"]["enabled"] is False

    r_put = client.put(
        "/api/dl302/cas/automation",
        json={
            "enabled": True,
            "event_trigger_enabled": True,
            "debounce_seconds": 30,
            "schedule_enabled": True,
            "schedule_hour": 3,
            "schedule_minute": 45,
            "fast_compute_only": True,
            "max_files_per_run": 15,
            "max_bytes_per_run_gb": 30,
            "quiet_window_enabled": True,
            "quiet_window_start": "01:00",
            "quiet_window_end": "06:00",
            "account_ids": [1],
            "target_account_ids": [2],
        },
    )
    assert r_put.status_code == 200
    assert r_put.json()["config"]["debounce_seconds"] == 30

    q1 = cas_automation.enqueue_cas_auto_paths(1, dir_paths=["/媒体库/剧集/A"], source="drama", db=db_session)
    q2 = cas_automation.enqueue_cas_auto_paths(1, dir_paths=["/媒体库/剧集/B"], source="monitor", db=db_session)
    assert q1["queued"] is True and q2["queued"] is True

    status = cas_automation.get_cas_automation_status(db_session)
    assert len(status["runtime"]["pending_debounce"]) == 1
    assert status["runtime"]["pending_debounce"][0]["dir_count"] == 2
    cas_automation.shutdown_cas_automation()
    cas_automation._SHUTTING_DOWN = False


# ==================== B 方案：内置只读 WebDAV（/dav/） ====================


def _setup_webdav_fixture(db_session, tmp_path: Path):
    webdav_accounts.reset_webdav_runtime_state()
    strm_root = tmp_path / "strm_root"
    movie_dir = strm_root / "电影" / "沙丘2 (2024)"
    tv_dir = strm_root / "剧集" / "三体 (2023)" / "Season 01"
    movie_dir.mkdir(parents=True)
    tv_dir.mkdir(parents=True)

    # 189 真 302 电影 + NFO + 海报 + 字幕
    (movie_dir / "沙丘2.2024.strm").write_text(
        "http://192.168.9.117:5116/dl2/189/%E7%94%B5%E5%BD%B1/%E6%B2%99%E4%B8%982%20(2024)/%E6%B2%99%E4%B8%982.2024.mkv?token=abc",
        encoding="utf-8",
    )
    (movie_dir / "movie.nfo").write_text("<movie><title>沙丘2</title></movie>", encoding="utf-8")
    (movie_dir / "poster.jpg").write_bytes(b"\xff\xd8\xff\xe0FAKEJPG")
    (movie_dir / "沙丘2.2024.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\n你好\n", encoding="utf-8")
    (movie_dir / ".DS_Store").write_bytes(b"hidden")

    # 夸克代理盘剧集
    (tv_dir / "三体.S01E01.strm").write_text(
        "http://192.168.9.117:5116/dl2/quark/%E5%89%A7%E9%9B%86/%E4%B8%89%E4%BD%93%20(2023)/Season%2001/%E4%B8%89%E4%BD%93.S01E01.mp4",
        encoding="utf-8",
    )

    db_session.add(
        DL302Setting(
            config_kv=f"StrmRootDir={strm_root};CASRootDir={tmp_path / 'cas_root'}"
        )
    )
    db_session.add(
        DriveAccount(
            id=1,
            name="189a",
            drive_type="cloud189",
            cookie="c=1",
            enabled=True,
            runtime_status="active",
            config_json="{}",
        )
    )
    # 缓存真实大文件体积（>4 GB BigInt）
    db_session.add(
        DriveAccountLsdirCache(
            account_id=1,
            drive_type="cloud189",
            fid="fid-dune2",
            full_path="/媒体库/电影/沙丘2 (2024)/沙丘2.2024.mkv",
            name="沙丘2.2024.mkv",
            is_dir=False,
            size=5 * 1024 * 1024 * 1024,
        )
    )
    db_session.commit()
    return strm_root


def test_webdav_security_auth_rate_limit_and_readonly_methods(db_session, tmp_path):
    _setup_webdav_fixture(db_session, tmp_path)
    client = _make_admin_client(db_session)

    # 默认关闭 -> 404
    assert client.get("/dav/").status_code == 404

    # 开启 + 创建全库账号与仅限 /电影 的家人子账号
    r_cfg = client.put(
        "/api/webdav/config",
        json={
            "enabled": True,
            "public_base_url": "https://dav.demo.test",
            "default_allow_proxy_fallback": False,
            "max_auth_failures_per_minute": 3,
        },
    )
    assert r_cfg.status_code == 200
    assert "location ^~ /dav" in r_cfg.json()["templates"]["frp_nginx_template"]
    assert "/电影" in r_cfg.json()["available_roots"]

    r_acc1 = client.post(
        "/api/webdav/accounts",
        json={"username": "owner", "password": "Owner#Pass123", "allowed_roots": []},
    )
    assert r_acc1.status_code == 200
    assert "password_hash" not in r_acc1.json()

    r_acc2 = client.post(
        "/api/webdav/accounts",
        json={"username": "family", "password": "Family#Pass123", "allowed_roots": ["/电影"]},
    )
    assert r_acc2.status_code == 200

    # 无凭据 -> 401 Basic
    r_noauth = client.request("PROPFIND", "/dav/", headers={"Depth": "1"})
    assert r_noauth.status_code == 401
    assert "Basic" in r_noauth.headers.get("www-authenticate", "")

    # OPTIONS (RaiDrive / Finder 探测)
    r_opt = client.options("/dav/", headers=_basic_header("owner", "Owner#Pass123"))
    assert r_opt.status_code == 200
    assert r_opt.headers.get("dav") == "1"
    assert "PROPFIND" in r_opt.headers.get("allow", "")
    assert r_opt.headers.get("ms-author-via") == "DAV"

    # 全部写方法一律 405 Read-Only
    owner_hdr = _basic_header("owner", "Owner#Pass123")
    for m in ("PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK"):
        r_w = client.request(m, "/dav/电影/test.mkv", headers=owner_hdr)
        assert r_w.status_code == 405, (m, r_w.status_code)

    # Depth: infinity 拒绝防 OOM
    r_inf = client.request("PROPFIND", "/dav/", headers={**owner_hdr, "Depth": "infinity"})
    assert r_inf.status_code == 403

    # 路径穿越防护
    r_trav = client.get("/dav/..%2F..%2Fetc/passwd", headers=owner_hdr)
    assert r_trav.status_code in (400, 404)

    # 家人子账号仅可见 /电影，不可访问 /剧集
    fam_hdr = _basic_header("family", "Family#Pass123")
    r_fam_root = client.request("PROPFIND", "/dav/", headers={**fam_hdr, "Depth": "1"})
    assert r_fam_root.status_code == 207
    xml_text = r_fam_root.text
    assert quote("电影") in xml_text
    assert quote("剧集") not in xml_text
    assert client.request("PROPFIND", "/dav/剧集/", headers={**fam_hdr, "Depth": "1"}).status_code == 403

    # 连续错密触发 IP 防爆破 429
    bad_hdr = _basic_header("owner", "WrongPassword")
    for _ in range(3):
        assert client.request("PROPFIND", "/dav/", headers={**bad_hdr, "Depth": "0"}).status_code == 401
    assert client.request("PROPFIND", "/dav/", headers={**bad_hdr, "Depth": "0"}).status_code == 429


def test_webdav_media_fusion_head_302_frp_guard_and_cas_promotion(db_session, tmp_path, monkeypatch):
    _setup_webdav_fixture(db_session, tmp_path)
    cas_dir = tmp_path / "cas_root"
    cas_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", lambda create=False: cas_dir)

    client = _make_admin_client(db_session)
    client.put(
        "/api/webdav/config",
        json={"enabled": True, "default_allow_proxy_fallback": False},
    )
    client.post(
        "/api/webdav/accounts",
        json={"username": "infuse", "password": "Infuse#Pass123", "allowed_roots": []},
    )
    hdr = {**_basic_header("infuse", "Infuse#Pass123"), "User-Agent": "Infuse-Direct/8.0"}

    # 1) PROPFIND 电影目录：.strm 隐藏并投影为 .mkv + 真实 5 GiB 体积 + NFO/海报/字幕直出 + 隐藏 .DS_Store
    movie_dav_dir = f"/dav/{quote('电影/沙丘2 (2024)', safe='/')}/"
    r_prop = client.request("PROPFIND", movie_dav_dir, headers={**hdr, "Depth": "1"})
    assert r_prop.status_code == 207
    root_el = ET.fromstring(r_prop.content)
    ns = {"D": "DAV:"}
    names = [el.text for el in root_el.findall(".//D:displayname", ns)]
    assert "沙丘2.2024.mkv" in names
    assert "movie.nfo" in names
    assert "poster.jpg" in names
    assert "沙丘2.2024.srt" in names
    assert "沙丘2.2024.strm" not in names
    assert ".DS_Store" not in names

    # 验证虚拟视频 <D:getcontentlength> == 5 GiB 且 <D:getcontenttype> == video/x-matroska
    mkv_resp = next(
        resp
        for resp in root_el.findall("D:response", ns)
        if resp.findtext(".//D:displayname", default="", namespaces=ns) == "沙丘2.2024.mkv"
    )
    assert mkv_resp.findtext(".//D:getcontentlength", namespaces=ns) == str(5 * 1024 * 1024 * 1024)
    assert mkv_resp.findtext(".//D:getcontenttype", namespaces=ns) == "video/x-matroska"
    assert mkv_resp.findtext(".//D:getetag", namespaces=ns).startswith('"')
    assert mkv_resp.findtext(".//D:getlastmodified", namespaces=ns).endswith("GMT")
    assert mkv_resp.findtext(".//D:creationdate", namespaces=ns).endswith("Z")

    # 2) 本地侧车直出（NFO / 字幕）
    r_nfo = client.get(f"{movie_dav_dir}movie.nfo", headers=hdr)
    assert r_nfo.status_code == 200
    assert "沙丘2" in r_nfo.text
    assert r_nfo.headers.get("x-webdav-source") == "local-sidecar"

    # 3) 虚拟视频 HEAD：0 次网盘 API 请求，直接返 200 OK + 真实 Content-Length + Accept-Ranges
    called_resolve: list[dict] = []

    def _fake_resolve(db, drive_key, clean_path, *, user_agent="", **kwargs):
        called_resolve.append({"drive": drive_key, "path": clean_path, "ua": user_agent})
        if drive_key == "quark":
            return (
                DirectLink(
                    url="https://cdn.quark.example/ep1.mp4",
                    fid="q1",
                    account_name="quark1",
                    account_id=2,
                    mode="proxy",
                ),
                "miss",
                12.0,
                0.0,
            )
        return (
            DirectLink(
                url=f"https://cdn.{drive_key}.example/video.mkv",
                fid="f189",
                account_name="189a",
                account_id=1,
                mode="redirect",
            ),
            "hit",
            5.0,
            2.0,
        )

    monkeypatch.setattr(webdav_service, "resolve_for_redirect", _fake_resolve)
    monkeypatch.setattr(webdav_service, "schedule_next_episode_prewarm", lambda **kwargs: None)

    mkv_url = f"{movie_dav_dir}{quote('沙丘2.2024.mkv')}"
    r_head = client.head(mkv_url, headers=hdr)
    assert r_head.status_code == 200
    assert r_head.headers.get("content-length") == str(5 * 1024 * 1024 * 1024)
    assert r_head.headers.get("accept-ranges") == "bytes"
    assert len(called_resolve) == 0  # 零上游网盘 API 请求！

    # 4) 真 302 盘 GET：返回 302 Found + 透传客户端 UA
    r_get = client.get(mkv_url, headers=hdr, follow_redirects=False)
    assert r_get.status_code == 302
    assert r_get.headers.get("location") == "https://cdn.189.example/video.mkv"
    assert r_get.headers.get("x-webdav-mode") == "302"
    assert called_resolve[-1]["ua"] == "Infuse-Direct/8.0"

    # 5) 夸克盘在 allow_proxy_fallback=False 时拒绝回退，保护 FRP 云服务器带宽
    quark_url = f"/dav/{quote('剧集/三体 (2023)/Season 01/三体.S01E01.mp4', safe='/')}"
    r_q_block = client.get(quark_url, headers=hdr, follow_redirects=False)
    assert r_q_block.status_code == 403
    assert r_q_block.headers.get("x-webdav-reason") == "PROXY_FALLBACK_DISABLED"

    # 6) 若存在 .cas 清单含 189 真 302 备源，自动提权为 302 Found（0 占用 FRP 流量！）
    q_cas = native_cas._safe_local_cas_path(
        str(cas_dir), "剧集/三体 (2023)/Season 01/三体.S01E01.mp4"
    )
    q_cas.parent.mkdir(parents=True, exist_ok=True)
    q_cas.write_text(
        json.dumps({"sources": [{"drive": "189", "path": "/媒体库/剧集/三体 (2023)/Season 01/三体.S01E01.mp4"}]}),
        encoding="utf-8",
    )
    r_q_cas = client.get(quark_url, headers=hdr, follow_redirects=False)
    assert r_q_cas.status_code == 302
    assert r_q_cas.headers.get("x-webdav-mode") == "302-cas-backup"
    assert r_q_cas.headers.get("location") == "https://cdn.189.example/video.mkv"

    # 7) 自检接口
    r_self = client.post("/api/webdav/self-test")
    assert r_self.status_code == 200
    assert r_self.json()["ok"] is True
