"""回归测试：v2.38.0 四项实战反馈修复（Issue 1 夸克空静态缓存与漏库告警 / Issue 2 夸克 TV API 真 302 / Issue 3 夸克外网多码率与 /dl/ Token 鉴权 / Issue 4 旧版 CASX .cas 兼容与防 404）。"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone

import pytest

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl2_redirect, native_cas
from app.services.dl302_settings import update_dl302_setting
from app.services.dl302_strm import rebuild_dl302_strm


def test_issue1_empty_static_cache_initial_scan_and_zero_cache_strm_warning(db_session, tmp_path, monkeypatch):
    from app.services import dl302_strm as strm_mod
    from app.services import drive_account_lsdir_scan as scan_mod

    acc = DriveAccount(
        name="夸克主号",
        drive_type="quark",
        cookie="cookie=demo_web_cookie",
        config_json=json.dumps(
            {
                "cookie": "cookie=demo_web_cookie",
                "strm_scan_path": "/影视",
                "lsdir_cache_path": "/影视",
                "static_lsdir_cache_path": "/影视",
            },
            ensure_ascii=False,
        ),
        enabled=True,
        runtime_status="active",
        is_default=True,
    )
    db_session.add(acc)
    db_session.commit()

    # 1) 启动恢复扫描遇到缓存为空且 static_lsdir_cache_path == lsdir_cache_path 时，必须放行首次静态扫描
    captured_calls: list[dict] = []

    def _fake_trigger(account_id, **kwargs):
        captured_calls.append({"account_id": account_id, **kwargs})
        return True

    class _SessionProxy:
        def __enter__(self):
            return db_session

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(scan_mod, "SessionLocal", lambda: _SessionProxy())
    monkeypatch.setattr(scan_mod, "trigger_drive_account_lsdir_targeted_scan", _fake_trigger)
    monkeypatch.setattr(scan_mod, "load_lsdir_scan_state", lambda *a, **kw: None)
    monkeypatch.setattr(scan_mod, "should_rescan_lsdir_path", lambda *a, **kw: True)

    rec = scan_mod.recover_incomplete_drive_account_lsdir_scans(source="startup.recover_lsdir")
    assert rec["queued"] == 1
    assert len(captured_calls) == 1
    assert captured_calls[0]["savepath"] == "/影视"
    assert captured_calls[0]["allow_static_path_rescan"] is True
    assert captured_calls[0]["include_static_base"] is True

    # 2) 手动刷新缓存（即使 rescan_static=False）遇到静态路径缓存为空也自动放行
    captured_calls.clear()
    monkeypatch.setattr(scan_mod, "clear_lsdir_scan_state", lambda *a, **kw: None)
    scan_mod.rebuild_drive_account_lsdir_cache_for_current_302_path(
        acc.id,
        source="manual",
        rebuild_dynamic=True,
        rescan_static=False,
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["allow_static_path_rescan"] is True

    # 3) STRM 生成时该账号缓存为 0，必须显式返回 empty_cache_accounts 与告警文案（不再静默漏库）
    strm_root = tmp_path / "strm_issue1"
    update_dl302_setting(
        db_session,
        payload={
            "strm_enabled": True,
            "strm_mode": "independent",
            "strm_layout": "flat",
            "strm_prefix_url": "http://192.168.9.117:5116",
        },
    )
    orig_load = strm_mod.load_effective_strm_config
    monkeypatch.setattr(
        strm_mod,
        "load_effective_strm_config",
        lambda db, *, mode=None: {**orig_load(db, mode=mode), "strm_root_dir": str(strm_root)},
    )
    res = rebuild_dl302_strm(db_session, trigger="test_issue1", persist_prefix_if_empty=False)
    assert res["ok"] is True
    assert len(res["empty_cache_accounts"]) == 1
    assert res["empty_cache_accounts"][0]["name"] == "夸克主号"
    assert "夸克主号" in res["message"]
    assert "缓存为 0" in res["message"]


def test_issue2_quark_tv_api_download_302_and_web_fallback(db_session, monkeypatch):
    from app.extensions.adapters.quark_adapter import QuarkAdapter

    ad = QuarkAdapter(
        cookie="__puus=web_demo",
        config={
            "cookie": "__puus=web_demo",
            "refresh_token": "rt_demo",
            "access_token": "at_expired",
            "device_id": "dev_demo_123",
        },
        account_name="夸克TV双凭据",
        no_login=True,
    )

    # 1) TV API 首次返回 token 过期，自动刷新一次后返回高速真 302 直链（mode=redirect）
    tv_calls = {"n": 0}

    def _fake_tv_req(cls, method, pathname, *, device_id, params=None, json_body=None, access_token=""):
        tv_calls["n"] += 1
        assert method == "GET" and pathname == "/file"
        assert params == {"method": "download", "fid": "fid_tv_001"}
        if tv_calls["n"] == 1:
            raise RuntimeError("401 token expired")
        assert access_token == "at_fresh_999"
        return {
            "errno": 0,
            "data": {
                "download_url": "https://cdn.quark.cn/fast_tv_video.mkv",
                "file_name": "玉簟秋.S01E35.mkv",
                "size": 3733519526,
            },
        }

    monkeypatch.setattr(QuarkAdapter, "_tv_api_request", classmethod(_fake_tv_req))
    monkeypatch.setattr(
        QuarkAdapter,
        "_tv_exchange_token",
        classmethod(lambda cls, *, device_id, value, is_refresh: {"access_token": "at_fresh_999", "refresh_token": "rt_fresh"}),
    )

    info = ad.get_download_info_by_fid("fid_tv_001")
    assert info["mode"] == "redirect"
    assert info["api_source"] == "tv"
    assert info["url"] == "https://cdn.quark.cn/fast_tv_video.mkv"
    assert info["headers"] == {}
    assert tv_calls["n"] == 2

    # 2) download_api="web" 强制走网页 PC API（mode=proxy + Cookie/Referer）
    monkeypatch.setattr(
        ad,
        "download",
        lambda fids: (
            {"code": 0, "data": [{"download_url": "https://dl-pc.quark.cn/web.mkv", "file_name": "web.mkv", "size": 100}]},
            "__puus=new_web",
        ),
    )
    info_web = ad.get_download_info_by_fid("fid_tv_001", download_api="web")
    assert info_web["mode"] == "proxy"
    assert info_web["api_source"] == "web"
    assert info_web["headers"]["Referer"] == "https://pan.quark.cn/"

    # 3) auto 模式下 TV API 报错时自动回退网页 PC API
    monkeypatch.setattr(
        QuarkAdapter,
        "_tv_api_request",
        classmethod(lambda cls, *a, **kw: (_ for _ in ()).throw(RuntimeError("upstream 500"))),
    )
    info_fb = ad.get_download_info_by_fid("fid_tv_001", download_api="auto")
    assert info_fb["mode"] == "proxy"
    assert info_fb["api_source"] == "web"


def test_issue3_quark_wan_streaming_quality_and_dl2_url_token(db_session, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.routes import dl2 as dl2_route
    from app.core.errors import ApiError
    from app.core.exception_handlers import api_error_handler
    from app.db.session import get_db
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.services import dl302_strm as strm_mod

    # 1) Quark TV method=streaming 解析 4k/super/high/low 档位
    ad = QuarkAdapter(
        cookie="__puus=web_demo",
        config={"cookie": "__puus=web_demo", "refresh_token": "rt", "access_token": "at_ok", "device_id": "dev1"},
        account_name="夸克流媒体",
        no_login=True,
    )
    monkeypatch.setattr(
        QuarkAdapter,
        "_tv_api_request",
        classmethod(
            lambda cls, method, pathname, *, device_id, params=None, json_body=None, access_token="": {
                "errno": 0,
                "data": {
                    "video_info": [
                        {"resolution": "4k", "url": "https://cdn.quark.cn/4k.mp4", "format": "mp4", "size": 5000000000},
                        {"resolution": "super", "url": "https://cdn.quark.cn/super.m3u8", "format": "m3u8", "size": 391000000},
                        {"resolution": "high", "url": "https://cdn.quark.cn/high.m3u8", "format": "m3u8", "size": 433000000},
                        {"resolution": "low", "url": "https://cdn.quark.cn/low.m3u8", "format": "m3u8", "size": 181000000},
                    ]
                },
            }
        ),
    )
    st_super = ad.get_download_info_by_fid("fid_s1", quality="super")
    assert st_super["mode"] == "redirect"
    assert st_super["api_source"] == "tv_streaming"
    assert st_super["quality"] == "super"
    assert st_super["url"] == "https://cdn.quark.cn/super.m3u8"

    # 2) LAN/WAN 判断
    assert dl2_redirect.is_ip_intranet("192.168.9.10", ["192.168.0.0/16"]) is True
    assert dl2_redirect.is_ip_intranet("203.0.113.88", ["192.168.0.0/16"]) is False

    # 3) 配置 dl2_url_token + quark_wan_streaming_enabled：STRM 自动带 ?token=，/dl/ 强制鉴权并按外网切 streaming
    update_dl302_setting(
        db_session,
        payload={
            "strm_enabled": True,
            "strm_mode": "independent",
            "strm_layout": "flat",
            "strm_prefix_url": "http://192.168.9.117:5116",
            "dl2_strm_drives": ["quark"],
            "quark_download_api": "auto",
            "quark_wan_streaming_enabled": True,
            "quark_wan_default_quality": "super",
            "dl2_url_token": "tok_secure_2026",
            "intranet_cidrs": ["192.168.0.0/16", "127.0.0.0/8"],
        },
    )
    acc = DriveAccount(
        name="夸克号",
        drive_type="quark",
        cookie="__puus=web_demo",
        config_json=json.dumps(
            {
                "cookie": "__puus=web_demo",
                "refresh_token": "rt",
                "access_token": "at_ok",
                "device_id": "dev1",
                "strm_scan_path": "/影视",
            },
            ensure_ascii=False,
        ),
        enabled=True,
        runtime_status="active",
        is_default=True,
    )
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="d0",
            fid="fid_s1",
            full_path="/影视/测试.mkv",
            name="测试.mkv",
            is_dir=False,
            size=1024,
            scanned_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()
    dl2_redirect.invalidate_dl2_routing_policy_cache()
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()

    strm_root = tmp_path / "strm_tok"
    orig_load = strm_mod.load_effective_strm_config
    monkeypatch.setattr(
        strm_mod,
        "load_effective_strm_config",
        lambda db, *, mode=None: {**orig_load(db, mode=mode), "strm_root_dir": str(strm_root)},
    )
    rebuild_dl302_strm(db_session, trigger="test_tok", persist_prefix_if_empty=False)
    written = (strm_root / "测试.strm").read_text(encoding="utf-8").strip()
    assert written.endswith("?token=tok_secure_2026")

    # 挂接精简 FastAPI 测试 /dl/quark 路由鉴权 + 外网多码率 307 + HEAD m3u8 MIME
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(dl2_route.router)
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(dl2_redirect, "_get_or_init_adapter", lambda *a, **kw: ad)
    monkeypatch.setattr(dl2_route, "get_client_ip", lambda req: "203.0.113.88")
    monkeypatch.setattr(dl2_route, "probe_redirect_head_meta", lambda *a, **kw: (391000000, "video/x-matroska"))

    client = TestClient(app)
    r_unauth = client.get("/dl/quark/测试.mkv", follow_redirects=False)
    assert r_unauth.status_code == 403
    assert r_unauth.json()["code"] == "DL2_TOKEN_INVALID"

    r_ok = client.get("/dl/quark/测试.mkv?token=tok_secure_2026", follow_redirects=False)
    assert r_ok.status_code == 307
    assert r_ok.headers["location"] == "https://cdn.quark.cn/super.m3u8"
    assert r_ok.headers["x-dl2-mode"] == "redirect"
    assert r_ok.headers["x-dl2-quality"] == "super"
    assert r_ok.headers["x-dl2-api-source"] == "tv_streaming"

    r_head = client.head("/dl/quark/测试.mkv?token=tok_secure_2026", follow_redirects=False)
    assert r_head.status_code == 200
    assert r_head.headers["content-type"] == "application/vnd.apple.mpegurl"


def test_issue4_legacy_casx_sidecar_parse_strm_guard_and_convert(db_session, tmp_path, monkeypatch):
    from app.services import cas_rapid_upload
    from app.services import dl302_strm as strm_mod

    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", lambda create=False: _ensure_dir(tmp_path / "cas_store", create))

    # 1) base64 编码的旧版 CASX v2 侧车准确解析
    legacy_payload = {
        "content_hash": "833c12ca" * 8,
        "create_time": "1792080605",
        "hash_algorithm": "SHA256",
        "name": "007：大战皇家赌场.2006.mkv",
        "schema_version": 2,
        "sha256": "833c12ca" * 8,
        "size": 53327626882,
        "sliceMd5": "833c12ca" * 4,
    }
    raw_b64 = base64.b64encode(json.dumps(legacy_payload, ensure_ascii=False).encode("utf-8"))
    parsed = native_cas.parse_cas_sidecar_bytes(raw_b64)
    assert parsed is not None
    assert parsed["format"] == "legacy_casx_hash"
    assert parsed["hashes"].sha256 == "833c12ca" * 8
    assert parsed["size"] == 53327626882

    # 2) 本地 cas_store 暂无清单时，STRM 生成必须跳过旧版 .cas（不再生成注定 404 的死链）并告警
    update_dl302_setting(
        db_session,
        payload={
            "strm_enabled": True,
            "strm_mode": "auto",
            "strm_prefix_url": "http://192.168.9.117:5116",
        },
    )
    acc139 = DriveAccount(
        name="移动云盘",
        drive_type="cloud139",
        cookie="authorization=demo_139",
        config_json=json.dumps({"authorization": "demo_139", "strm_scan_path": "/影视"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        is_default=True,
    )
    db_session.add(acc139)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc139.id,
            drive_type="cloud139",
            parent_fid="d1",
            fid="f_cas_1",
            full_path="/影视/电影/007.mkv.cas",
            name="007.mkv.cas",
            is_dir=False,
            size=len(raw_b64),
            scanned_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    strm_root = tmp_path / "strm_cas"
    orig_load = strm_mod.load_effective_strm_config
    monkeypatch.setattr(
        strm_mod,
        "load_effective_strm_config",
        lambda db, *, mode=None: {**orig_load(db, mode=mode), "strm_root_dir": str(strm_root)},
    )
    res_before = rebuild_dl302_strm(db_session, trigger="test_cas_guard", persist_prefix_if_empty=False)
    assert res_before["generated_files"] == 0
    assert res_before["skipped_unmanaged_cas_count"] == 1
    assert "旧版 .cas" in res_before["message"]

    # 3) 运行时 /dl2/cas 遇到未命中秒传的旧版 CASX 侧车时，返回清晰可执行的 DL2_CAS_LEGACY_UNCONVERTED (422)
    monkeypatch.setattr(native_cas.AdapterFactory, "create_adapter", lambda *a, **kw: object())
    monkeypatch.setattr(
        native_cas,
        "_download_small_cloud_cas_bytes",
        lambda db, *, clean_path, preferred_drive="": (raw_b64, acc139, "/影视/电影/007.mkv.cas"),
    )
    monkeypatch.setattr(
        cas_rapid_upload,
        "attempt_rapid_upload",
        lambda *a, **kw: cas_rapid_upload.RapidUploadResult(drive_type="cloud139", matched=False, reason="not_found"),
    )
    dl2_redirect.dl2_link_cache.clear()
    with pytest.raises(dl2_redirect.Dl2Error) as exc_legacy:
        dl2_redirect.resolve_for_redirect(db_session, "cas", "电影/007.mkv.cas", nocache=True)
    assert exc_legacy.value.code == "DL2_CAS_LEGACY_UNCONVERTED"
    assert exc_legacy.value.http_status == 422

    # 4) 当移动 139 SHA256 秒传命中（直接命中源账号本身，走真实 Cloud139Adapter._personal_kd_post 接口）时，
    #    一键迁移转换生成本地 cas_store/cas/<剥离前缀路径>.cas 标准清单，sources 指向真实秒传视频 fid（绝非 572B sidecar），此后 STRM 即可正常纳管
    kd_calls: list[tuple[str, dict, str]] = []
    auth_called = {"n": 0}

    class _FakeCloud139Adapter:
        DRIVE_TYPE = "cloud139"
        is_active = False

        def _ensure_authenticated(self):
            auth_called["n"] += 1
            self.is_active = True

        def mkdir(self, dir_path: str):
            return {"code": 0, "data": {"fid": "139_dir_legacy_casx"}}

        def _personal_kd_post(self, path: str, body: dict, sign_catalog_id: str = "/"):
            kd_calls.append((path, dict(body), sign_catalog_id))
            # 真实 Cloud139Adapter._personal_kd_post 已解包 data 字段，直接返回 dict
            return {
                "rapidUpload": True,
                "exist": False,
                "fileId": "139_rapid_fid_ok",
                "fileName": body.get("name"),
            }

    fake_139 = _FakeCloud139Adapter()
    monkeypatch.setattr(native_cas.AdapterFactory, "create_adapter", lambda *a, **kw: fake_139)
    # 恢复真实的 attempt_rapid_upload，端到端校验 _rapid_cloud139 -> _personal_kd_post
    monkeypatch.undo()
    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", lambda create=True: _ensure_dir(tmp_path / "cas_store", create))
    monkeypatch.setattr(
        strm_mod,
        "load_effective_strm_config",
        lambda db, *, mode=None: {**orig_load(db, mode=mode), "strm_root_dir": str(strm_root)},
    )
    monkeypatch.setattr(
        native_cas,
        "_download_small_cloud_cas_bytes",
        lambda db, *, clean_path, preferred_drive="": (raw_b64, acc139, "/影视/电影/007.mkv.cas"),
    )
    monkeypatch.setattr(native_cas.AdapterFactory, "create_adapter", lambda *a, **kw: fake_139)

    # 4a) probe_rapid_upload_readonly 亦能识别 _personal_kd_post
    probe_res = cas_rapid_upload.probe_rapid_upload_readonly(
        fake_139,
        "cloud139",
        file_name="007：大战皇家赌场.2006.mkv",
        hashes=parsed["hashes"],
    )
    assert probe_res.ready is True

    # 4b) Dry-Run 统计并剥离 /影视/ 前缀
    mig_dry = native_cas.migrate_legacy_casx_files(db_session, dry_run=True)
    assert mig_dry["unmanaged_count"] == 1
    assert mig_dry["sample_paths"] == ["电影/007.mkv.cas"]

    # 4c) 正式迁移：调用 _personal_kd_post("/hcy/file/create", ..., "139_dir_legacy_casx") 在移动本盘秒传（53 GB 大片）
    mig_real = native_cas.migrate_legacy_casx_files(db_session, dry_run=False, limit=10)
    assert mig_real["converted"] == 1
    assert auth_called["n"] >= 1
    assert len(kd_calls) == 1
    req_path, req_body, req_sign = kd_calls[0]
    assert req_path == "/hcy/file/create"
    assert req_sign == "139_dir_legacy_casx"
    assert req_body["parentFileId"] == "139_dir_legacy_casx"
    assert req_body["contentHash"] == "833c12ca" * 8
    assert req_body["contentHashAlgorithm"] == "SHA256"
    assert req_body["size"] == 53327626882

    # 4d) 验证 Linux 大小写安全（落盘小写 cas/）且 sources[0] 为秒传真实视频 fid，绝非 f_cas_1 侧车
    expected_local = tmp_path / "cas_store" / "cas" / "电影" / "007.mkv.cas"
    assert expected_local.is_file()
    manifest = native_cas.read_local_cas_manifest("电影/007.mkv.cas")
    assert manifest is not None
    assert len(manifest["sources"]) == 1
    assert manifest["sources"][0]["drive"] == "139"
    assert manifest["sources"][0]["account_id"] == acc139.id
    assert manifest["sources"][0]["fid"] == "139_rapid_fid_ok"
    assert manifest["sources"][0]["fid"] != "f_cas_1"
    assert native_cas.has_playable_local_cas_manifest("电影/007.mkv.cas") is True
    assert native_cas.has_playable_local_cas_manifest("影视/电影/007.mkv.cas") is True

    # 4e) 转换完成后重新构建 STRM，该 .cas 即可正常生成可播放 .strm 且不再被拦截
    res_after = rebuild_dl302_strm(db_session, trigger="test_cas_after_migrate", persist_prefix_if_empty=False)
    assert res_after["generated_files"] == 1
    assert res_after["skipped_unmanaged_cas_count"] == 0


def _ensure_dir(path, create: bool):
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def test_d53_library_health_root_not_found_and_no_strm_pollution(db_session, tmp_path):
    from app.core.errors import ApiError
    from app.services import library_health

    acc = DriveAccount(
        name="媒体盘",
        drive_type="quark",
        cookie="c=1",
        config_json=json.dumps({"cookie": "c=1", "strm_scan_path": "/媒体库"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        is_default=True,
    )
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="d0",
            fid="f_ok",
            full_path="/媒体库/电影/沙丘2 (2024)/沙丘2.2024.mkv",
            name="沙丘2.2024.mkv",
            is_dir=False,
            size=4 * 1024 ** 3,
            scanned_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    # 准备本地 .strm 目录（复现 D-53 现场：库内有缓存且磁盘有 .strm）
    strm_root = tmp_path / "strm_d53"
    (strm_root / "电影" / "沙丘2 (2024)").mkdir(parents=True, exist_ok=True)
    (strm_root / "电影" / "沙丘2 (2024)" / "沙丘2.2024.strm").write_text("http://127.0.0.1/dl2/quark/x.mkv", encoding="utf-8")

    # 1) 合法 root 校验通过并返回 root_matched_rows=1
    assert library_health.validate_library_health_root(db_session, root="/媒体库", strm_root_override=str(strm_root)) == 1
    rep_ok = library_health.scan_library_health(db_session, root="/媒体库", strm_root_override=str(strm_root))
    assert rep_ok["root_matched_rows"] == 1
    assert rep_ok["total_videos"] == 1

    # 2) 不存在的 root 必须直接 404 LIBRARY_HEALTH_ROOT_NOT_FOUND
    with pytest.raises(ApiError) as exc_nf:
        library_health.validate_library_health_root(db_session, root="/媒体库/不存在X", strm_root_override=str(strm_root))
    assert exc_nf.value.code == "LIBRARY_HEALTH_ROOT_NOT_FOUND"
    assert exc_nf.value.http_status == 404

    # 3) 即便直接调 scan_library_health，也不得在数据库缓存非空时回退拉取无关本地 .strm 污染报告
    rep_bad = library_health.scan_library_health(db_session, root="/媒体库/不存在X", strm_root_override=str(strm_root))
    assert rep_bad["root_matched_rows"] == 0
    assert rep_bad["total_videos"] == 0
    assert rep_bad["counts"]["quality_unknown"] == 0
    assert rep_bad["counts"]["unknown_subtitle"] == 0


def test_o4_workflow_check_conflicts_validates_step_config(db_session):
    from types import SimpleNamespace

    from app.api.routes import workflows as wf_route
    from app.core.errors import ApiError
    from app.schemas.workflows import WorkflowConflictCheckIn, WorkflowStepConfig

    # 1) 非法布尔值 skip_post_actions="yes" 在预检接口即返回 400 WORKFLOW_STEP_CONFIG_INVALID
    bad_payload = WorkflowConflictCheckIn(
        enabled=True,
        trigger_type="cron",
        crontab="0 */2 * * *",
        steps=[
            WorkflowStepConfig(
                module="monitor_organize",
                enabled=True,
                config={"task_ids": [1], "skip_post_actions": "yes"},
            )
        ],
    )
    with pytest.raises(ApiError) as exc_inv:
        wf_route.check_workflow_conflicts(payload=bad_payload, db=db_session, current=SimpleNamespace())
    assert exc_inv.value.code == "WORKFLOW_STEP_CONFIG_INVALID"
    assert exc_inv.value.http_status == 400

    # 2) 合法布尔值 skip_post_actions=True 正常返回预检结果（list）
    ok_payload = WorkflowConflictCheckIn(
        enabled=True,
        trigger_type="cron",
        crontab="0 */2 * * *",
        steps=[
            WorkflowStepConfig(
                module="monitor_organize",
                enabled=True,
                config={"task_ids": [1], "skip_post_actions": True},
            )
        ],
    )
    res = wf_route.check_workflow_conflicts(payload=ok_payload, db=db_session, current=SimpleNamespace())
    assert isinstance(res, list)

