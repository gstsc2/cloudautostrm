"""v2.57.4 专项回归测试：
1. STRM 首屏总开关移除（后端默认常开、STRM_ENABLED=0 应急关、刷缓存不暗填前缀、无前缀改布局不重写、无扫描路径前置拦截 no_scan_path）；
2. 123 网盘原生云端移动 move_files（Web /b/api/file/mod_pid + /a 回退 + OpenAPI /api/v1/file/move）；
3. 蓝光原盘归集扩展：4K/蓝光封装电影（.mkv/.mp4）、自定义关键词、只限电影过滤剧集、多版本目录保留原作品名分离及可选同名外挂字幕联动。
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.router import api_router
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.db.base import Base
from app.db.session import get_db
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.user import User
from app.services import bluray_migrate, dl302_settings, dl302_strm
from app.services.background_jobs import background_job_manager
from app.services.dl302_strm_parts import incremental_ops, jobs as strm_jobs


def _make_isolated_file_db(tmp_path: Path, name: str):
    eng = create_engine(
        f"sqlite:///{(tmp_path / name).as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    Sess = sessionmaker(bind=eng, autoflush=False, future=True)
    return eng, Sess


def _build_admin_client(SessionCls):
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
        u = User(id=1, username="admin", email="admin@test.local", hashed_password="x", is_active=True)
        return CurrentUser(user=u, roles=["admin"], permissions={p[0] for p in PERMISSIONS_SEED})

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


# ==================== 1. STRM 默认常开与前置门控 ====================


def test_strm_enabled_defaults_true_and_env_killswitch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng, Sess = _make_isolated_file_db(tmp_path, "strm_default.db")
    try:
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            # 模拟旧库历史落盘的 StrmEnabled=false
            st.config_kv = dl302_settings.serialize_dl302_config_kv({"StrmEnabled": "false"})
            db.commit()

            cfg = dl302_settings.load_dl302_config(st)
            assert cfg["strm_enabled"] is True

            monkeypatch.setenv("STRM_ENABLED", "0")
            cfg_off = dl302_settings.load_dl302_config(st)
            assert cfg_off["strm_enabled"] is False
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_strm_sync_requires_scan_path_and_cache_refresh_or_layout_switch_does_not_autofill_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    eng, Sess = _make_isolated_file_db(tmp_path, "strm_gates.db")
    try:
        client = _build_admin_client(Sess)
        with Sess() as db:
            acc_no_path = DriveAccount(
                name="123无路径",
                drive_type="123pan",
                cookie="authorization=Bearer tok",
                config_json="{}",
                enabled=True,
                runtime_status="active",
            )
            acc_cache_only = DriveAccount(
                name="115刷缓存",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                config_json=json.dumps({"lsdir_cache_path": "/影视"}),
                enabled=True,
                runtime_status="active",
            )
            db.add_all([acc_no_path, acc_cache_only])
            db.commit()
            no_path_id = int(acc_no_path.id)
            cache_only_id = int(acc_cache_only.id)

        # 1) 尚未配置前缀 URL 时，切换「生成方式」仅保存偏好，不偷填前缀也不触发 0-API 重写
        with patch("app.api.routes.dl302_settings.rebuild_dl302_strm") as mock_rebuild:
            r_patch = client.patch("/api/dl302/config", json={"strm_mode": "independent", "strm_layout": "flat"})
            assert r_patch.status_code == 200
            body = r_patch.json()
            assert body["strm_layout"] == "flat"
            assert not (body.get("strm_prefix_url") or "")
            mock_rebuild.assert_not_called()

        # 2) 网盘账号「刷新目录缓存」不偷填 strm_prefix_url
        with patch(
            "app.api.routes.drive_accounts.rebuild_drive_account_lsdir_cache_for_current_302_path",
            return_value={"account_id": cache_only_id, "queued": True, "reason": "ok"},
        ):
            r_ref = client.post(f"/api/drive-accounts/{cache_only_id}/lsdir-cache/refresh", json={})
            assert r_ref.status_code == 200
        with Sess() as db:
            cfg_after_ref = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
            assert not (cfg_after_ref.get("strm_prefix_url") or "")

        # 3) 对未配置扫描路径的账号提交同步，直接返回 no_scan_path 且不偷填前缀
        with Sess() as db:
            res_no_path = strm_jobs.submit_strm_sync_job(db, mode="full", account_ids=[no_path_id], refresh_first=True)
            assert res_no_path["ok"] is False
            assert res_no_path["reason"] == "no_scan_path"
            assert "扫描路径" in res_no_path["message"]
            cfg_still_empty = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
            assert not (cfg_still_empty.get("strm_prefix_url") or "")
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


# ==================== 2. 123 网盘原生云端移动 ====================


def test_pan123_move_files_web_and_openapi_channels():
    assert Pan123Adapter.supports_move is True
    assert AdapterFactory.supports_move("123pan") is True

    # A) Web Cookie / Token 通道：/b/api/file/mod_pid（验证大写 FileId 结构 + /a 回退）
    web_adapter = Pan123Adapter(cookie="authorization=Bearer web_tok", no_login=True)
    web_adapter.savepath_fid["/old"] = "1001"
    calls: list[tuple[str, str, dict]] = []

    def _fake_web_req(method, path, **kw):
        calls.append((method, path, dict(kw.get("json_data") or {})))
        if path == "/b/api/file/mod_pid":
            return {"code": 500, "message": "temp"}
        return {"code": 0, "message": "ok", "data": {}}

    with (
        patch.object(web_adapter, "_has_openapi_credentials", return_value=False),
        patch.object(web_adapter, "_ensure_login", return_value=True),
        patch.object(web_adapter, "_request", side_effect=_fake_web_req),
    ):
        res = web_adapter.move_files(["1001", "1002"], "2000")

    assert res["code"] == 0
    assert web_adapter.savepath_fid == {}
    assert [c[1] for c in calls] == ["/b/api/file/mod_pid", "/a/api/file/mod_pid"]
    assert calls[0][2]["fileIdList"] == [{"FileId": 1001}, {"FileId": 1002}]
    assert calls[0][2]["parentFileId"] == 2000
    assert calls[0][2]["event"] == "fileMove"

    # B) OpenAPI 通道：/api/v1/file/move
    open_adapter = Pan123Adapter(
        config={"open_client_id": "cid", "open_client_secret": "csec"},
        no_login=True,
    )
    open_calls: list[tuple[str, str, dict]] = []

    def _fake_open_req(method, path, **kw):
        open_calls.append((method, path, dict(kw.get("json_data") or {})))
        return {"code": 0, "message": "ok", "data": {}}

    with (
        patch.object(open_adapter, "_has_openapi_credentials", return_value=True),
        patch.object(open_adapter, "_openapi_request", side_effect=_fake_open_req),
    ):
        res_open = open_adapter.move_files(["3001"], "4000")

    assert res_open["code"] == 0
    assert open_calls == [("POST", "/api/v1/file/move", {"fileIDs": [3001], "toParentFileID": 4000})]


# ==================== 3. 蓝光原盘封装电影 (.mkv/.mp4) 多版本分离 ====================


def test_bluray_remux_mkv_mp4_movie_only_custom_keywords_and_sidecar_split(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("XXM_TESTING", "1")
    eng, Sess = _make_isolated_file_db(tmp_path, "bluray_mkv.db")
    monkeypatch.setattr(bluray_migrate, "SessionLocal", Sess)
    gb = 1024 * 1024 * 1024

    try:
        with Sess() as db:
            acc123 = DriveAccount(
                name="123主力",
                drive_type="123pan",
                cookie="authorization=Bearer tok",
                config_json=json.dumps({"strm_scan_path": "/video"}),
                enabled=True,
            )
            db.add(acc123)
            db.flush()
            acc_id = int(acc123.id)

            db.add_all(
                [
                    # 场景 1: 多版本混合电影目录（1080P + 普通 4K WEB-DL + 4K 蓝光原盘 .mkv + 同名前缀字幕 + 通用海报/NFO）
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="0", fid="d_v", name="video", full_path="/video", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_v", fid="d_mv", name="电影", full_path="/video/电影", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="d_term", name="终结者 (2026)", full_path="/video/电影/终结者 (2026)", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_1080", name="终结者.2026.1080p.mkv", full_path="/video/电影/终结者 (2026)/终结者.2026.1080p.mkv", is_dir=False, size=8 * gb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_4k_web", name="终结者.2026.2160p.UHD.WEB-DL.mkv", full_path="/video/电影/终结者 (2026)/终结者.2026.2160p.UHD.WEB-DL.mkv", is_dir=False, size=24 * gb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_remux", name="终结者.2026.4K原盘.mkv", full_path="/video/电影/终结者 (2026)/终结者.2026.4K原盘.mkv", is_dir=False, size=62 * gb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_remux_sub", name="终结者.2026.4K原盘.chi.ass", full_path="/video/电影/终结者 (2026)/终结者.2026.4K原盘.chi.ass", is_dir=False, size=120_000),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_1080_sub", name="终结者.2026.1080p.srt", full_path="/video/电影/终结者 (2026)/终结者.2026.1080p.srt", is_dir=False, size=80_000),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_nfo", name="movie.nfo", full_path="/video/电影/终结者 (2026)/movie.nfo", is_dir=False, size=4096),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_poster", name="poster.jpg", full_path="/video/电影/终结者 (2026)/poster.jpg", is_dir=False, size=200_000),
                    # 场景 2: 独占目录的 MP4 蓝光原盘电影（整目录移动）
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="d_dune", name="沙丘2 (2024)", full_path="/video/电影/沙丘2 (2024)", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_dune", fid="f_dune_mp4", name="沙丘2.2024.2160p.BluRay.Remux.mp4", full_path="/video/电影/沙丘2 (2024)/沙丘2.2024.2160p.BluRay.Remux.mp4", is_dir=False, size=58 * gb),
                    # 场景 3: 电视剧 Remux（只针对电影 → 必须过滤！）
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_v", fid="d_tv", name="电视剧", full_path="/video/电视剧", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_tv", fid="f_tv_ep", name="权力的游戏.S01E01.2160p.BluRay.Remux.mkv", full_path="/video/电视剧/权力的游戏/Season 01/权力的游戏.S01E01.2160p.BluRay.Remux.mkv", is_dir=False, size=35 * gb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="f_ep_in_mv", name="黑袍纠察队.S04E01.Remux.mkv", full_path="/video/电影/黑袍纠察队.S04E01.Remux.mkv", is_dir=False, size=30 * gb),
                    # 场景 4: 自定义关键词电影（如 杜比原盘）
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="f_custom", name="阿凡达2.2022.杜比精选版.mkv", full_path="/video/电影/阿凡达2.2022.杜比精选版.mkv", is_dir=False, size=45 * gb),
                ]
            )
            db.commit()

            # A) 默认关键词扫描：命中 终结者 4K原盘（多版本分离）+ 沙丘2 MP4（独占整目录），排除 1080P、UHD.WEB-DL 与全部剧集
            res = bluray_migrate.scan_bluray_discs(
                db,
                account_id=acc_id,
                source_root="/video",
                target_dir="/video/蓝光原盘",
                include_bdmv=True,
                include_iso=True,
                include_remux_video=True,
                min_video_size_gb=20,
                move_matching_sidecars=True,
            )
            assert res["remux_video_count"] == 2
            by_src = {it["source_path"]: it for it in res["items"]}

            term = by_src["/video/电影/终结者 (2026)/终结者.2026.4K原盘.mkv"]
            assert term["supports_move"] is True
            assert term["kind"] == "remux_file"
            assert term["move_unit"] == "file"
            assert term["dest_parent_dir"] == "/video/蓝光原盘/终结者 (2026)"
            assert term["dest_path"] == "/video/蓝光原盘/终结者 (2026)/终结者.2026.4K原盘.mkv"
            assert term["matching_sidecar_count"] == 1

            dune = by_src["/video/电影/沙丘2 (2024)"]
            assert dune["kind"] == "remux_dir"
            assert dune["move_unit"] == "dir"
            assert dune["dest_path"] == "/video/蓝光原盘/沙丘2 (2024)"

            # 禁止把多版本混合目录以 dir 模式整搬
            with pytest.raises(ApiError) as ei_mixed:
                bluray_migrate._validate_bluray_plan(
                    db,
                    target_dir="/video/蓝光原盘",
                    items=[{"account_id": acc_id, "source_path": "/video/电影/终结者 (2026)", "move_unit": "dir"}],
                )
            assert ei_mixed.value.code == "BLURAY_SOURCE_PROTECTED"

            # B) 自定义关键词扫描
            res_kw = bluray_migrate.scan_bluray_discs(
                db,
                account_id=acc_id,
                source_root="/video",
                target_dir="/video/蓝光原盘",
                include_bdmv=False,
                include_iso=False,
                include_remux_video=True,
                min_video_size_gb=20,
                video_keywords="杜比精选版",
            )
            assert [it["source_path"] for it in res_kw["items"]] == ["/video/电影/阿凡达2.2022.杜比精选版.mkv"]

            # C) 执行多版本单文件分离 + 可选同名前缀字幕联动
            eff_target, per_account = bluray_migrate._validate_bluray_plan(
                db,
                target_dir="/video/蓝光原盘",
                items=[
                    {
                        "account_id": acc_id,
                        "source_path": term["source_path"],
                        "source_fid": term["source_fid"],
                        "move_unit": "file",
                        "dest_parent_dir": term["dest_parent_dir"],
                        "size_bytes": term["size_bytes"],
                    }
                ],
            )

        moved_calls: list[tuple[list[str], str]] = []
        path_to_fid = {
            "/video/电影/终结者 (2026)/终结者.2026.4K原盘.mkv": "f_remux",
            "/video/电影/终结者 (2026)/终结者.2026.4K原盘.chi.ass": "f_remux_sub",
        }

        class _Fake123:
            supports_move = True

            def move_files(self, fids, to_pdir_fid):
                moved_calls.append((list(fids), str(to_pdir_fid)))
                return {"code": 0, "message": "ok"}

        monkeypatch.setattr(bluray_migrate, "_load_adapter_for_move", lambda _acc: _Fake123())
        monkeypatch.setattr(bluray_migrate.applier, "resolve_fid_with_fallback", lambda _ad, p: path_to_fid.get(p))
        monkeypatch.setattr(
            bluray_migrate.applier,
            "ensure_dir_path",
            lambda _ad, p, cache, create=True: cache.setdefault(p, f"fid:{p}"),
        )
        monkeypatch.setattr(bluray_migrate.applier, "list_dir_names", lambda _ad, _fid, only_files=False: set())
        monkeypatch.setattr(bluray_migrate.applier, "verify_move_landed", lambda *_a, **_kw: (True, ""))

        class _DummyCtx:
            cancelled = False

        import threading

        exec_res = bluray_migrate._execute_bluray_job(
            "bluray-test-mkv",
            target_dir=eff_target,
            per_account=per_account,
            conflict_policy="skip",
            sync_strm=False,
            move_matching_sidecars=True,
            cancel_ev=threading.Event(),
            ctx=_DummyCtx(),  # type: ignore[arg-type]
        )
        assert exec_res["status"] == "completed"
        assert exec_res["moved"] == 1
        assert exec_res["sidecars_moved"] == 1
        assert moved_calls == [
            (["f_remux"], "fid:/video/蓝光原盘/终结者 (2026)"),
            (["f_remux_sub"], "fid:/video/蓝光原盘/终结者 (2026)"),
        ]

        # 原目录的 1080P、普通 4K、1080P 字幕、通用 movie.nfo/poster.jpg 全部完好保留；原盘与专属字幕已移至目标目录
        with Sess() as db:
            paths = set(db.scalars(select(DriveAccountLsdirCache.full_path)).all())
            assert "/video/蓝光原盘/终结者 (2026)/终结者.2026.4K原盘.mkv" in paths
            assert "/video/蓝光原盘/终结者 (2026)/终结者.2026.4K原盘.chi.ass" in paths
            assert "/video/电影/终结者 (2026)/终结者.2026.1080p.mkv" in paths
            assert "/video/电影/终结者 (2026)/终结者.2026.2160p.UHD.WEB-DL.mkv" in paths
            assert "/video/电影/终结者 (2026)/终结者.2026.1080p.srt" in paths
            assert "/video/电影/终结者 (2026)/movie.nfo" in paths
            assert "/video/电影/终结者 (2026)/poster.jpg" in paths
            assert "/video/电影/终结者 (2026)/终结者.2026.4K原盘.mkv" not in paths
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


# ==================== 4. 审计 NO-GO 专项防回归（B-01 ~ B-03, M-01 ~ M-03） ====================


def test_audit_b01_bdmv_internal_m2ts_never_extracted_in_scan_or_execute(tmp_path: Path):
    """B-01: 无论 include_bdmv 开关状态或伪造 execute 请求，严禁抽离 /BDMV/STREAM/*.m2ts 或 /BDMV 子目录毁盘。"""
    eng, Sess = _make_isolated_file_db(tmp_path, "audit_b01.db")
    gb = 1024 * 1024 * 1024
    try:
        with Sess() as db:
            acc = DriveAccount(name="123-b01", drive_type="123pan", cookie="authorization=Bearer tok", config_json="{}", enabled=True)
            db.add(acc)
            db.flush()
            acc_id = int(acc.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="0", fid="d_mv", name="电影", full_path="/video/电影", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="d_av", name="阿凡达 (2009)", full_path="/video/电影/阿凡达 (2009)", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_av", fid="d_bdmv", name="BDMV", full_path="/video/电影/阿凡达 (2009)/BDMV", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_bdmv", fid="d_st", name="STREAM", full_path="/video/电影/阿凡达 (2009)/BDMV/STREAM", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_st", fid="f_m2ts", name="00001.m2ts", full_path="/video/电影/阿凡达 (2009)/BDMV/STREAM/00001.m2ts", is_dir=False, size=60 * gb),
                ]
            )
            db.commit()

            # 即使取消勾选 include_bdmv 且清空关键词，扫描端也绝不可把 BDMV 内部 .m2ts 识别为可搬封装电影
            scan_res = bluray_migrate.scan_bluray_discs(
                db,
                account_id=acc_id,
                source_root="/video",
                target_dir="/video/蓝光原盘",
                include_bdmv=False,
                include_iso=False,
                include_remux_video=True,
                min_video_size_gb=1,
                video_keywords="",
            )
            assert scan_res["total_found"] == 0

            # 伪造 execute 请求直指 /BDMV/STREAM/00001.m2ts 或 /BDMV 目录 -> 必须拦截
            for bad_item in (
                {"account_id": acc_id, "source_path": "/video/电影/阿凡达 (2009)/BDMV/STREAM/00001.m2ts", "move_unit": "file"},
                {"account_id": acc_id, "source_path": "/video/电影/阿凡达 (2009)/BDMV", "move_unit": "dir"},
            ):
                with pytest.raises(ApiError) as ei:
                    bluray_migrate._validate_bluray_plan(db, target_dir="/video/蓝光原盘", items=[bad_item])
                assert ei.value.code == "BLURAY_SOURCE_PROTECTED"
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_audit_b02_execute_guard_blocks_small_videos_and_webdl_rips(tmp_path: Path):
    """B-02: 执行端 _verify_bluray_source_in_cache 必须校验体积底线并拦截 WEB-DL/WEBRip 伪造请求。"""
    eng, Sess = _make_isolated_file_db(tmp_path, "audit_b02.db")
    mb = 1024 * 1024
    gb = 1024 * mb
    try:
        with Sess() as db:
            acc = DriveAccount(name="123-b02", drive_type="123pan", cookie="authorization=Bearer tok", config_json="{}", enabled=True)
            db.add(acc)
            db.flush()
            acc_id = int(acc.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="0", fid="d_mv", name="电影", full_path="/video/电影", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="f_50m", name="短片.mkv", full_path="/video/电影/短片.mkv", is_dir=False, size=50 * mb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="f_500m", name="普通电影.1080p.mkv", full_path="/video/电影/普通电影.1080p.mkv", is_dir=False, size=500 * mb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="f_webdl", name="终结者.2026.2160p.UHD.WEB-DL.mkv", full_path="/video/电影/终结者.2026.2160p.UHD.WEB-DL.mkv", is_dir=False, size=24 * gb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="f_tiny_iso", name="tiny.iso", full_path="/video/电影/tiny.iso", is_dir=False, size=10 * mb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="d_small", name="普通片 (2024)", full_path="/video/电影/普通片 (2024)", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_small", fid="f_small_in", name="普通片.2024.mkv", full_path="/video/电影/普通片 (2024)/普通片.2024.mkv", is_dir=False, size=500 * mb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="d_web", name="流媒体 (2024)", full_path="/video/电影/流媒体 (2024)", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_web", fid="f_web_in", name="流媒体.2024.2160p.WEBRip.mkv", full_path="/video/电影/流媒体 (2024)/流媒体.2024.2160p.WEBRip.mkv", is_dir=False, size=22 * gb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="f_ok", name="终结者.2026.4K原盘.mkv", full_path="/video/电影/终结者.2026.4K原盘.mkv", is_dir=False, size=55 * gb),
                ]
            )
            db.commit()

            for bad_item in (
                {"account_id": acc_id, "source_path": "/video/电影/短片.mkv", "move_unit": "file"},
                {"account_id": acc_id, "source_path": "/video/电影/普通电影.1080p.mkv", "move_unit": "file"},
                {"account_id": acc_id, "source_path": "/video/电影/终结者.2026.2160p.UHD.WEB-DL.mkv", "move_unit": "file"},
                {"account_id": acc_id, "source_path": "/video/电影/tiny.iso", "move_unit": "file"},
                {"account_id": acc_id, "source_path": "/video/电影/普通片 (2024)", "move_unit": "dir"},
                {"account_id": acc_id, "source_path": "/video/电影/流媒体 (2024)", "move_unit": "dir"},
            ):
                with pytest.raises(ApiError) as ei:
                    bluray_migrate._validate_bluray_plan(db, target_dir="/video/蓝光原盘", items=[bad_item])
                assert ei.value.code == "BLURAY_SOURCE_PROTECTED", f"应拦截 {bad_item}"

            # 合法大体积原盘封装电影仍正常放行
            _target, plan = bluray_migrate._validate_bluray_plan(
                db,
                target_dir="/video/蓝光原盘",
                items=[{"account_id": acc_id, "source_path": "/video/电影/终结者.2026.4K原盘.mkv", "move_unit": "file"}],
            )
            assert len(plan[acc_id]) == 1
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_audit_b03_reconcile_orphan_strm_fail_closed_when_prefix_url_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """B-03: strm_enabled 默认常开后，strm_prefix_url 为空或 0 账号空预期清单时，孤儿对账必须 Fail-Closed 保护存量 /strm。"""
    eng, Sess = _make_isolated_file_db(tmp_path, "audit_b03.db")
    strm_root = tmp_path / "existing_strm"
    legacy_dir = strm_root / "LegacyMovies" / "Avatar (2009)"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_strm = legacy_dir / "Avatar.strm"
    legacy_nfo = legacy_dir / "movie.nfo"
    legacy_strm.write_text("http://legacy.local/d/Avatar.mkv\n", encoding="utf-8")
    legacy_nfo.write_text("<movie><title>Avatar</title></movie>", encoding="utf-8")
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))

    try:
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    dl302_settings.DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                    dl302_settings.DL302_STRM_PREFIX_URL_KEY: "",
                }
            )
            db.commit()

            # 1) 空前缀 URL（未激活 STRM）-> 04:17 定时巡检必须跳过，绝不搬入 .trash/
            res_empty = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="cron.0417")
            assert res_empty["ok"] is False
            assert res_empty["reason"] == "no_prefix_url"
            assert res_empty["trashed_count"] == 0
            assert legacy_strm.exists()
            assert legacy_nfo.exists()
            assert not (strm_root / ".trash").exists()

            # 2) 即便手动填了前缀 URL 但 0 个启用网盘账号 -> 也 Fail-Closed 保护存量目录
            dl302_settings.update_dl302_setting(db, payload={"strm_prefix_url": "http://127.0.0.1:5116"})
            db.commit()
            res_no_acc = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="cron.0417")
            assert res_no_acc["ok"] is False
            assert res_no_acc["reason"] == "no_scan_path"
            assert res_no_acc["trashed_count"] == 0
            assert legacy_strm.exists()
            assert legacy_nfo.exists()
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_audit_m01_split_sidecar_isolation_real_landing_check_and_local_strm_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """M-01: 多版本分离绝不偷兄弟字幕与共享 <片名>-poster.jpg，逐条真落盘核验，并同步搬迁本地 /strm 伴随镜像。"""
    import threading

    monkeypatch.setenv("XXM_TESTING", "1")
    eng, Sess = _make_isolated_file_db(tmp_path, "audit_m01.db")
    monkeypatch.setattr(bluray_migrate, "SessionLocal", Sess)
    monkeypatch.setattr(incremental_ops, "validate_strm_root_path", lambda p: str(p))
    gb = 1024 * 1024 * 1024

    strm_root = tmp_path / "strm_m01"
    old_local_dir = strm_root / "123主力" / "电影" / "终结者 (2026)"
    old_local_dir.mkdir(parents=True, exist_ok=True)
    (old_local_dir / "终结者.strm").write_text("http://127.0.0.1:5116/dl2/123pan/video/电影/终结者 (2026)/终结者.mkv\n", encoding="utf-8")
    (old_local_dir / "终结者.chi.ass").write_text("[Script Info]\nTitle: 4K", encoding="utf-8")
    (old_local_dir / "终结者.1080p.strm").write_text("http://127.0.0.1:5116/dl2/123pan/video/电影/终结者 (2026)/终结者.1080p.mkv\n", encoding="utf-8")
    (old_local_dir / "终结者.1080p.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n1080p\n", encoding="utf-8")
    (old_local_dir / "终结者-poster.jpg").write_bytes(b"JPGDATA")

    try:
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    dl302_settings.DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                    dl302_settings.DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                    dl302_settings.DL302_STRM_MODE_KEY: "independent",
                    dl302_settings.DL302_STRM_LAYOUT_KEY: "account",
                    dl302_settings.DL302_DL2_STRM_DRIVES_KEY: "123pan",
                }
            )
            acc = DriveAccount(
                name="123主力",
                drive_type="123pan",
                cookie="authorization=Bearer tok",
                config_json=json.dumps({"strm_scan_path": "/video"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.flush()
            acc_id = int(acc.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="0", fid="d_v", name="video", full_path="/video", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_v", fid="d_mv", name="电影", full_path="/video/电影", is_dir=True),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_mv", fid="d_term", name="终结者 (2026)", full_path="/video/电影/终结者 (2026)", is_dir=True),
                    # 短 stem 原盘文件 vs 更长 stem 的 1080p 兄弟文件
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_main", name="终结者.mkv", full_path="/video/电影/终结者 (2026)/终结者.mkv", is_dir=False, size=60 * gb),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_1080", name="终结者.1080p.mkv", full_path="/video/电影/终结者 (2026)/终结者.1080p.mkv", is_dir=False, size=8 * gb),
                    # 兄弟字幕与共享 <片名>-poster.jpg（绝不可被偷走）
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_sib_srt", name="终结者.1080p.srt", full_path="/video/电影/终结者 (2026)/终结者.1080p.srt", is_dir=False, size=50_000),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_poster", name="终结者-poster.jpg", full_path="/video/电影/终结者 (2026)/终结者-poster.jpg", is_dir=False, size=180_000),
                    # 目标专属字幕：chi.ass 真落盘；eng.srt 模拟未落盘（真实 verify_move_landed 必须拒绝迁移其缓存）
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_chi", name="终结者.chi.ass", full_path="/video/电影/终结者 (2026)/终结者.chi.ass", is_dir=False, size=90_000),
                    DriveAccountLsdirCache(account_id=acc_id, drive_type="123pan", parent_fid="d_term", fid="f_eng", name="终结者.eng.srt", full_path="/video/电影/终结者 (2026)/终结者.eng.srt", is_dir=False, size=70_000),
                ]
            )
            db.commit()

            # 1) 扫描预览仅计入 chi.ass + eng.srt（2 个），绝不计入 1080p.srt 与 -poster.jpg
            scan_res = bluray_migrate.scan_bluray_discs(
                db,
                account_id=acc_id,
                source_root="/video",
                target_dir="/video/蓝光原盘",
                include_bdmv=False,
                include_iso=False,
                include_remux_video=True,
                min_video_size_gb=20,
                video_keywords="",
                move_matching_sidecars=True,
            )
            assert len(scan_res["items"]) == 1
            item = scan_res["items"][0]
            assert item["matching_sidecar_count"] == 2

            eff_target, per_account = bluray_migrate._validate_bluray_plan(
                db,
                target_dir="/video/蓝光原盘",
                items=[
                    {
                        "account_id": acc_id,
                        "source_path": item["source_path"],
                        "move_unit": "file",
                        "dest_parent_dir": item["dest_parent_dir"],
                        "size_bytes": item["size_bytes"],
                    }
                ],
            )

        # 2) 使用真实 verify_move_landed（不 mock！）与真实 apply_incremental_strm_ops
        landed_in_dest: list[dict] = []
        path_to_fid = {
            "/video/电影/终结者 (2026)/终结者.mkv": "f_main",
            "/video/电影/终结者 (2026)/终结者.chi.ass": "f_chi",
            "/video/电影/终结者 (2026)/终结者.eng.srt": "f_eng",
        }
        fid_to_meta = {
            "f_main": {"fid": "f_main", "file_name": "终结者.mkv", "dir": False},
            "f_chi": {"fid": "f_chi", "file_name": "终结者.chi.ass", "dir": False},
            # f_eng 故意不写入 landed_in_dest，模拟云端静默丢文件
        }

        class _RealCheck123:
            supports_move = True
            verify_move_after_call = True

            def move_files(self, fids, to_pdir_fid):
                for fid in fids:
                    if fid in fid_to_meta:
                        landed_in_dest.append(fid_to_meta[fid])
                return {"code": 0, "message": "ok"}

            def ls_dir(self, dir_fid, max_items=0):
                if dir_fid == "fid:/video/蓝光原盘/终结者 (2026)":
                    return {"code": 0, "data": {"list": list(landed_in_dest)}}
                return {"code": 0, "data": {"list": []}}

        monkeypatch.setattr(bluray_migrate, "_load_adapter_for_move", lambda _acc: _RealCheck123())
        monkeypatch.setattr(bluray_migrate.applier, "resolve_fid_with_fallback", lambda _ad, p: path_to_fid.get(p))
        monkeypatch.setattr(
            bluray_migrate.applier,
            "ensure_dir_path",
            lambda _ad, p, cache, create=True: cache.setdefault(p, f"fid:{p}"),
        )
        monkeypatch.setattr(bluray_migrate, "notify_mutation", lambda *_a, **_kw: None)

        class _DummyCtx:
            cancelled = False

        res_exec = bluray_migrate._execute_bluray_job(
            "bluray-m01",
            target_dir=eff_target,
            per_account=per_account,
            conflict_policy="skip",
            sync_strm=True,
            move_matching_sidecars=True,
            cancel_ev=threading.Event(),
            ctx=_DummyCtx(),  # type: ignore[arg-type]
        )
        assert res_exec["status"] == "completed"
        assert res_exec["moved"] == 1
        assert res_exec["sidecars_moved"] == 1  # 仅真正落盘的 chi.ass 计入

        with Sess() as db:
            paths = set(db.scalars(select(DriveAccountLsdirCache.full_path)).all())
            assert "/video/蓝光原盘/终结者 (2026)/终结者.mkv" in paths
            assert "/video/蓝光原盘/终结者 (2026)/终结者.chi.ass" in paths
            # 未落盘的 eng.srt 绝不可误迁缓存
            assert "/video/蓝光原盘/终结者 (2026)/终结者.eng.srt" not in paths
            assert "/video/电影/终结者 (2026)/终结者.eng.srt" in paths
            # 兄弟字幕与共享海报完好留在原目录
            assert "/video/电影/终结者 (2026)/终结者.1080p.srt" in paths
            assert "/video/电影/终结者 (2026)/终结者-poster.jpg" in paths

        # 本地 /strm：主视频 .strm 与已落盘 chi.ass 已搬至新目录；兄弟 1080p .strm/字幕与海报留在原目录
        new_local_dir = strm_root / "123主力" / "蓝光原盘" / "终结者 (2026)"
        assert (new_local_dir / "终结者.strm").is_file()
        assert (new_local_dir / "终结者.chi.ass").is_file()
        assert not (old_local_dir / "终结者.strm").exists()
        assert not (old_local_dir / "终结者.chi.ass").exists()
        assert (old_local_dir / "终结者.1080p.strm").is_file()
        assert (old_local_dir / "终结者.1080p.srt").is_file()
        assert (old_local_dir / "终结者-poster.jpg").is_file()
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_audit_m02_pan123_pure_openapi_mkdir_rename_partial_batch_clear_and_get_fids_file():
    """M-02: 纯 OpenAPI 账号 mkdir/rename 走官方端点不报 401，分批移动中途失败清缓存，get_fids 末段直认文件。"""
    ad = Pan123Adapter(
        config={"open_client_id": "cid", "open_client_secret": "csec"},
        no_login=True,
    )
    assert ad._has_openapi_credentials() is True
    assert ad._has_web_credentials() is False

    open_calls: list[tuple[str, str, dict]] = []

    def _fake_open_req(method, path, **kw):
        body = dict(kw.get("json_data") or {})
        open_calls.append((method, path, body))
        if path == "/upload/v1/file/mkdir":
            return {"code": 0, "message": "ok", "data": {"dirID": 200}}
        if path == "/api/v1/file/name":
            return {"code": 0, "message": "ok", "data": None}
        if path == "/api/v1/file/move":
            # 第 1 批成功、第 2 批失败
            if len(body.get("fileIDs") or []) == 100:
                return {"code": 0, "message": "ok", "data": {}}
            return {"code": 500, "message": "second batch failed", "data": None}
        return {"code": 500, "message": "unexpected"}

    def _fake_ls_dir(fid, max_items=0):
        if str(fid) == "0":
            return {"code": 0, "data": {"list": [{"fid": "100", "file_name": "video", "dir": True}]}}
        if str(fid) == "100":
            return {"code": 0, "data": {"list": [{"fid": "3001", "file_name": "终结者.mkv", "dir": False}]}}
        return {"code": 0, "data": {"list": []}}

    with (
        patch.object(ad, "_ensure_login", side_effect=AssertionError("纯 OpenAPI 不应触发 Web 登录")),
        patch.object(ad, "_openapi_request", side_effect=_fake_open_req),
        patch.object(ad, "ls_dir", side_effect=_fake_ls_dir),
    ):
        # 1) mkdir 走 OpenAPI /upload/v1/file/mkdir
        r_mk = ad.mkdir("/video/蓝光原盘")
        assert r_mk["code"] == 0
        assert r_mk["data"]["fid"] == "200"
        assert ad.savepath_fid["/video/蓝光原盘"] == "200"

        # 2) rename 走 OpenAPI PUT /api/v1/file/name 并清 savepath_fid
        r_rn = ad.rename("3001", "终结者.4K原盘.mkv")
        assert r_rn["code"] == 0
        assert ad.savepath_fid == {}

        # 3) move_files 分批（150 项 -> 100 + 50）第 2 批失败仍必须清空 savepath_fid
        ad.savepath_fid["/video/stale"] = "999"
        r_mv = ad.move_files([str(i) for i in range(1, 151)], "200")
        assert r_mv["code"] == 500
        assert ad.savepath_fid == {}

        # 4) get_fids 纯 OpenAPI 可用且末段直接解析普通文件（仅缓存目录不缓存文件）
        fids = ad.get_fids(["/video/终结者.mkv"])
        assert fids == [{"file_path": "/video/终结者.mkv", "fid": "3001"}]
        assert ad.savepath_fid.get("/video") == "100"
        assert "/video/终结者.mkv" not in ad.savepath_fid

    assert ("POST", "/upload/v1/file/mkdir", {"name": "蓝光原盘", "parentID": 100}) in open_calls
    assert ("PUT", "/api/v1/file/name", {"fileId": 3001, "fileName": "终结者.4K原盘.mkv"}) in open_calls


def test_audit_m03_three_prefix_url_persist_gates_stay_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """M-03: 0 账号 refresh_first=False、run_strm_sync(dry_run=True) 与 POST /api/dl302/strm/generate 均绝不暗填持久化 strm_prefix_url。"""
    from types import SimpleNamespace

    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    eng, Sess = _make_isolated_file_db(tmp_path, "audit_m03.db")
    strm_root = tmp_path / "strm_m03"
    strm_root.mkdir(parents=True, exist_ok=True)
    dummy_req = SimpleNamespace(
        headers={"host": "nas.local:5116"},
        url=SimpleNamespace(scheme="http", netloc="nas.local:5116"),
    )

    try:
        client = _build_admin_client(Sess)
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    dl302_settings.DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                    dl302_settings.DL302_STRM_PREFIX_URL_KEY: "",
                }
            )
            db.commit()

            # 1) submit_strm_sync_job（0 账号 + refresh_first=False）不持久化前缀 URL
            r_sub = strm_jobs.submit_strm_sync_job(
                db,
                request=dummy_req,  # type: ignore[arg-type]
                mode="full",
                refresh_first=False,
            )
            assert r_sub["ok"] is False
            assert r_sub["reason"] == "no_prefix_url"
            cfg1 = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
            assert not (cfg1.get("strm_prefix_url") or "")

        # 2) POST /api/dl302/strm/generate（0 扫描路径账号）返回 ok=False 且不持久化前缀 URL
        r_gen = client.post(
            "/api/dl302/strm/generate",
            json={"mode": "independent", "persist_prefix_if_empty": True},
        )
        assert r_gen.status_code == 200
        assert r_gen.json()["ok"] is False
        assert "扫描路径" in r_gen.json()["message"]
        with Sess() as db:
            cfg2 = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
            assert not (cfg2.get("strm_prefix_url") or "")

            # 3) 绑定已配扫描路径账号后，run_strm_sync(dry_run=True) 仅内存预览，绝不持久化前缀 URL
            acc = DriveAccount(
                name="123-m03",
                drive_type="123pan",
                cookie="authorization=Bearer tok",
                config_json=json.dumps({"strm_scan_path": "/video"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()

            r_dry = dl302_strm.run_strm_sync(
                db,
                request=dummy_req,  # type: ignore[arg-type]
                mode="full",
                dry_run=True,
                refresh_first=False,
            )
            assert r_dry["ok"] is True
            assert r_dry["dry_run"] is True
            cfg3 = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
            assert not (cfg3.get("strm_prefix_url") or "")
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_reaudit_rb1_reconcile_skips_when_prefix_present_and_only_unconfigured_chase_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """R-B1: 老库留存非空 StrmPrefixURL 且仅有未配 strm_scan_path（或仅暂存目录）的启用追剧账号时，孤儿对账必须 Fail-Closed 保护外部 /strm。"""
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    eng, Sess = _make_isolated_file_db(tmp_path, "reaudit_rb1.db")
    strm_root = tmp_path / "strm_rb1"
    ext_strm = strm_root / "ExternalMovies" / "KeepMe.strm"
    ext_strm.parent.mkdir(parents=True, exist_ok=True)
    ext_strm.write_text("http://external.local/video/KeepMe.mkv\n", encoding="utf-8")

    try:
        monkeypatch.setattr(
            "app.services.drive_account_lsdir_scan.scan_is_complete",
            lambda **_kw: True,
        )
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    dl302_settings.DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                    dl302_settings.DL302_STRM_PREFIX_URL_KEY: "http://192.168.1.9:5116",
                }
            )
            # 启用追剧账号 1：完全未配扫描路径；启用追剧账号 2：仅配默认转存暂存目录
            db.add_all(
                [
                    DriveAccount(
                        name="chase-no-path",
                        drive_type="123pan",
                        cookie="authorization=Bearer tok1",
                        config_json=json.dumps({}),
                        enabled=True,
                        runtime_status="active",
                    ),
                    DriveAccount(
                        name="chase-staging-only",
                        drive_type="123pan",
                        cookie="authorization=Bearer tok2",
                        config_json=json.dumps({"default_transfer_dir": "/转存目录"}),
                        enabled=True,
                        runtime_status="active",
                    ),
                ]
            )
            db.commit()

            res_exec = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="cron.0417")
            assert res_exec["ok"] is False
            assert res_exec["reason"] == "no_scan_path"
            assert res_exec["trashed_count"] == 0
            assert ext_strm.is_file()
            assert not (strm_root / ".trash").exists()

            res_dry = dl302_strm.reconcile_orphan_strm_files(db, dry_run=True, trigger="manual")
            assert res_dry["ok"] is False
            assert res_dry["reason"] == "no_scan_path"
            assert res_dry["orphan_count"] == 0
            assert ext_strm.is_file()
    finally:
        eng.dispose()


def test_reaudit_rm1_async_submit_strm_sync_job_dry_run_empty_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """R-M1: 已配扫描路径但库内 strm_prefix_url 为空时，异步预演 submit_strm_sync_job(dry_run=True) 须用内存派生前缀跑通且不写库不落盘。"""
    from types import SimpleNamespace

    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    eng, Sess = _make_isolated_file_db(tmp_path, "reaudit_rm1.db")
    monkeypatch.setattr("app.db.session.SessionLocal", Sess)
    strm_root = tmp_path / "strm_rm1"
    strm_root.mkdir(parents=True, exist_ok=True)
    dummy_req = SimpleNamespace(
        headers={"host": "nas.local:5116"},
        url=SimpleNamespace(scheme="http", netloc="nas.local:5116"),
    )

    try:
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    dl302_settings.DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                    dl302_settings.DL302_STRM_PREFIX_URL_KEY: "",
                }
            )
            acc = DriveAccount(
                name="123-rm1",
                drive_type="123pan",
                cookie="authorization=Bearer tok",
                config_json=json.dumps({"strm_scan_path": "/video"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.flush()
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="123pan",
                    fid="5001",
                    parent_fid="100",
                    name="终结者.mkv",
                    is_dir=False,
                    size=4 * 1024**3,
                    full_path="/video/终结者 (2026)/终结者.mkv",
                )
            )
            db.commit()

            sub = strm_jobs.submit_strm_sync_job(
                db,
                request=dummy_req,  # type: ignore[arg-type]
                mode="full",
                dry_run=True,
                refresh_first=False,
            )
            assert sub["ok"] is True, sub
            assert sub.get("async") is True
            job_id = str(sub["job_id"])

        assert background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True) is True
        detail = strm_jobs.get_strm_sync_job(job_id)
        assert detail["finished"] is True
        assert detail["status"] == "success", detail
        res = detail["result"]
        assert res["ok"] is True
        assert res["dry_run"] is True
        assert res["candidates"] == 1
        assert res["added"] == 1
        assert list(strm_root.rglob("*.strm")) == []

        with Sess() as db:
            cfg = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
            assert not (cfg.get("strm_prefix_url") or "")
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_reaudit_rm2_pan123_dual_cred_web_fallback_and_pure_openapi_delete():
    """R-M2: 双凭据回退 Web 必须触发 _login() 获取 Authorization 防空头 401；纯 OpenAPI delete() 走 /api/v1/file/trash 且清缓存。"""
    # 1) 双凭据（OpenAPI + Web 账密，尚无 authorization，且 is_active=True 模拟 OpenAPI 初始化完成）
    dual = Pan123Adapter(
        cookie="",
        config={
            "open_client_id": "cid",
            "open_client_secret": "csec",
            "open_access_token": "open_tok",
            "username": "13800138000",
            "password": "web_password",
        },
        account_name="123-dual",
        no_login=True,
    )
    dual.is_active = True
    assert dual._authorization == ""

    login_calls = 0
    seen_web_auth: list[str] = []

    def _fake_login():
        nonlocal login_calls
        login_calls += 1
        dual._set_authorization("Bearer fresh_web_tok")
        return {"code": 200, "message": "ok", "data": {"token": "fresh_web_tok"}}

    def _fake_web_req(method, path, **kw):
        seen_web_auth.append(dual._authorization)
        assert dual._authorization == "Bearer fresh_web_tok", "回退 Web 前必须完成登录获取 Authorization"
        return {"code": 0, "message": "ok", "data": {}}

    with (
        patch.object(dual, "_openapi_request", return_value={"code": 500, "message": "openapi error", "data": None}),
        patch.object(dual, "_login", side_effect=_fake_login),
        patch.object(dual, "_request", side_effect=_fake_web_req),
    ):
        r_mv = dual.move_files(["1001"], "200")
        assert r_mv["code"] == 0
    assert login_calls == 1
    assert seen_web_auth == ["Bearer fresh_web_tok"]

    # 2) 纯 OpenAPI 账号：delete() 走 POST /api/v1/file/trash（含分批与部分失败清缓存），且 Web 专用 _ensure_login() 返回 False 不裸打请求
    pure = Pan123Adapter(
        cookie="",
        config={
            "open_client_id": "cid",
            "open_client_secret": "csec",
            "open_access_token": "open_tok",
        },
        account_name="123-pure-del",
        no_login=True,
    )
    pure.is_active = True
    assert pure._ensure_login() is False

    trash_calls: list[tuple[str, str, dict]] = []

    def _fake_open_trash(method, path, **kw):
        body = dict(kw.get("json_data") or {})
        trash_calls.append((method, path, body))
        if path == "/api/v1/file/trash":
            if len(body.get("fileIDs") or []) == 50:
                return {"code": 500, "message": "second batch failed", "data": None}
            return {"code": 0, "message": "ok", "data": None}
        return {"code": 500, "message": "unexpected"}

    with (
        patch.object(pure, "_ensure_login", side_effect=AssertionError("纯 OpenAPI delete 不应触发 Web 登录")),
        patch.object(pure, "_openapi_request", side_effect=_fake_open_trash),
    ):
        pure.savepath_fid["/video/old"] = "888"
        r_del_ok = pure.delete(["3001", "3002"])
        assert r_del_ok["code"] == 0
        assert pure.savepath_fid == {}

        pure.savepath_fid["/video/stale"] = "999"
        r_del_partial = pure.delete([str(i) for i in range(1, 151)])
        assert r_del_partial["code"] == 500
        assert pure.savepath_fid == {}

    assert ("POST", "/api/v1/file/trash", {"fileIDs": [3001, 3002]}) in trash_calls


def test_playback_only_unconfigured_accounts_never_scanned_from_root_during_strm_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """未配置默认媒体库/STRM 目录的纯播放号与仅配暂存目录的追剧号，在 STRM 全量/增量同步与账号清单中自动跳过，绝不回退扫描根目录 '/'。"""
    from types import SimpleNamespace

    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    eng, Sess = _make_isolated_file_db(tmp_path, "playback_skip.db")
    monkeypatch.setattr("app.db.session.SessionLocal", Sess)
    strm_root = tmp_path / "strm_pb_skip"
    strm_root.mkdir(parents=True, exist_ok=True)

    refresh_calls: list[tuple[int, str]] = []

    def _fake_refresh_paths(account_id: int, **kwargs):
        refresh_calls.append((int(account_id), str(kwargs.get("savepath") or "")))
        return SimpleNamespace(
            scanned_dirs=1,
            cached_items=1,
            failed_dirs=0,
            recovered_failed_dirs=0,
            failed_dir_paths=(),
            pending_dirs=0,
            paused=False,
            last_error="",
        )

    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
        _fake_refresh_paths,
    )
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.is_account_scan_running",
        lambda _aid: False,
    )
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.scan_is_complete",
        lambda *_a, **_kw: True,
    )

    try:
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    dl302_settings.DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                    dl302_settings.DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                    dl302_settings.DL302_STRM_MODE_KEY: "independent",
                }
            )
            acc_lib = DriveAccount(
                name="123-主媒体库",
                drive_type="123pan",
                cookie="authorization=Bearer tok_lib",
                config_json=json.dumps({"default_library_root": "/video"}),
                enabled=True,
                runtime_status="active",
            )
            acc_playback = DriveAccount(
                name="123-纯播放号",
                drive_type="123pan",
                cookie="authorization=Bearer tok_pb",
                config_json=json.dumps({}),
                enabled=True,
                runtime_status="active",
            )
            acc_transfer = DriveAccount(
                name="123-仅转存号",
                drive_type="123pan",
                cookie="authorization=Bearer tok_tr",
                config_json=json.dumps({"default_transfer_dir": "/转存目录"}),
                enabled=True,
                runtime_status="active",
            )
            db.add_all([acc_lib, acc_playback, acc_transfer])
            db.flush()
            lib_id, pb_id = int(acc_lib.id), int(acc_playback.id)
            db.add(
                DriveAccountLsdirCache(
                    account_id=lib_id,
                    drive_type="123pan",
                    fid="9001",
                    parent_fid="100",
                    name="终结者.mkv",
                    is_dir=False,
                    size=4 * 1024**3,
                    full_path="/video/终结者 (2026)/终结者.mkv",
                )
            )
            db.commit()

            # 1) 全量同步（全部账号）：仅扫描 acc_lib 的 /video，绝不扫描 acc_playback / acc_transfer 或 '/'
            res_all = dl302_strm.run_strm_sync(
                db,
                mode="full",
                account_ids=None,
                refresh_first=True,
                dry_run=False,
            )
            assert res_all["ok"] is True, res_all
            assert refresh_calls == [(lib_id, "/video")]
            assert set(res_all.get("skipped_unconfigured_accounts") or []) == {"123-纯播放号", "123-仅转存号"}
            assert res_all["added"] == 1

            # 2) 显式指定纯播放号同步 -> 拒绝并 0 扫盘
            refresh_calls.clear()
            res_pb = dl302_strm.run_strm_sync(
                db,
                mode="full",
                account_ids=[pb_id],
                refresh_first=True,
            )
            assert res_pb["ok"] is False
            assert res_pb["reason"] == "no_scan_path"
            assert refresh_calls == []

            # 3) get_active_strm_sync_job 的 accounts 下拉与 submit_strm_sync_job 仅包含已配目录账号
            active_meta = strm_jobs.get_active_strm_sync_job(db)
            assert [a["id"] for a in active_meta["accounts"]] == [lib_id]

            sub = strm_jobs.submit_strm_sync_job(
                db,
                mode="full",
                account_ids=None,
                dry_run=True,
                refresh_first=False,
            )
            db.commit()
            assert sub["ok"] is True
            assert sub["accounts_total"] == 1
            assert sub["account_ids"] == [lib_id]

        assert background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True) is True

        # 4) 纯播放号失活不阻断正常媒体库账号的孤儿对账
        with Sess() as db:
            pb_row = db.get(DriveAccount, pb_id)
            assert pb_row is not None
            pb_row.runtime_status = "auth_error"
            db.commit()
            rec = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="test")
            assert rec["ok"] is True, rec
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_secrets_json_dual_process_cold_boot_race_and_hot_zero_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """双进程冷启并发初始化 secrets.json 绝不触发 .json.tmp 抢写 FileNotFoundError，且全部进程读到完全一致的 4 键；热启动 0 写盘。"""
    import os
    import subprocess
    import sys

    data_dir = tmp_path / "cold_secrets"
    data_dir.mkdir(parents=True, exist_ok=True)
    backend_dir = Path(__file__).resolve().parents[1]

    env = dict(os.environ)
    env["APP_DATA_DIR"] = str(data_dir)
    for k in ("JWT_SECRET_KEY", "REFRESH_TOKEN_PEPPER", "INTERNAL_RUNTIME_NOTIFY_TOKEN", "CREDENTIAL_ENCRYPTION_KEY"):
        env.pop(k, None)

    code = (
        "import json; "
        "from app.core.settings import _load_or_init_secrets; "
        "print(json.dumps(_load_or_init_secrets(), sort_keys=True))"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=str(backend_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    results: list[dict[str, str]] = []
    for proc in procs:
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, f"child failed rc={proc.returncode} err={err}"
        results.append(json.loads(out.strip()))

    # 1) 4 个并发子进程拿到的 4 键必须完全一致，无临时文件残留
    assert all(r == results[0] for r in results)
    assert set(results[0].keys()) >= {
        "jwt_secret_key",
        "refresh_token_pepper",
        "internal_runtime_notify_token",
        "credential_encryption_key",
    }
    assert list(data_dir.glob(".secrets.tmp.*")) == []
    assert not (data_dir / "secrets.json.tmp").exists()

    # 2) 热启动快路径：文件已齐全时不再触发写盘（mtime 不变）
    sec_file = data_dir / "secrets.json"
    assert sec_file.is_file()
    mtime_before = sec_file.stat().st_mtime_ns
    monkeypatch.setenv("APP_DATA_DIR", str(data_dir))
    from app.core.settings import _load_or_init_secrets

    hot_data = _load_or_init_secrets()
    assert hot_data == results[0]
    assert sec_file.stat().st_mtime_ns == mtime_before


def test_staging_b1_patch_config_and_rebuild_preserve_external_strm_when_zero_configured_accounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """STAGING-B1: 0 已配扫描路径账号（0 账号、纯播放号/仅转存号或纯 TV 缺 Cookie 号）下，
    PATCH /api/dl302/config 写非空前缀、submit_strm_rebuild_job、rebuild_dl302_strm 及写盘内核
    均绝不误删外部未纳管 /strm/ExternalMovies/KeepMe.strm，也不生成空 manifest。
    """
    from types import SimpleNamespace

    from app.api.routes import dl302_settings as route_mod
    from app.core.settings import settings as app_settings
    from app.schemas.dl302_settings import DL302ConfigUpdateIn
    from app.services.dl302_strm_parts.streaming_writer import write_strm_files_streaming

    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    monkeypatch.setattr("app.services.playback_sync.notify_playback_sync", lambda **_kw: None)
    monkeypatch.setattr(route_mod.audit, "write_audit_log", lambda *_a, **_kw: None)

    eng, Sess = _make_isolated_file_db(tmp_path, "staging_b1.db")
    monkeypatch.setattr("app.db.session.SessionLocal", Sess)
    strm_root = tmp_path / "strm_staging_b1"
    ext_strm = strm_root / "ExternalMovies" / "KeepMe.strm"
    ext_strm.parent.mkdir(parents=True, exist_ok=True)
    ext_content = "http://external.local/video/KeepMe.mkv\n"
    ext_strm.write_text(ext_content, encoding="utf-8")

    fake_req = SimpleNamespace(
        headers={"user-agent": "pytest", "host": "192.168.9.120:15116"},
        client=SimpleNamespace(host="192.168.9.120"),
        url=SimpleNamespace(scheme="http", netloc="192.168.9.120:15116"),
    )
    fake_cur = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))

    def _assert_external_intact() -> None:
        assert ext_strm.is_file(), "外部未纳管 KeepMe.strm 被误删！"
        assert ext_strm.read_text(encoding="utf-8") == ext_content
        assert list(strm_root.glob(".dl302_strm_manifest_*")) == []
        assert list(strm_root.glob(".dl302_strm_hashes_*")) == []

    try:
        with Sess() as db:
            # 1) Case A：0 账号下模拟真实生产环境（environment="production" 且无 PYTEST_CURRENT_TEST）
            monkeypatch.setattr(app_settings, "environment", "production")
            monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

            out_prod = route_mod.patch_dl302_config(
                request=fake_req,  # type: ignore[arg-type]
                payload=DL302ConfigUpdateIn(
                    strm_root_dir=str(strm_root),
                    strm_prefix_url="http://192.168.9.120:15116",
                    strm_mode="independent",
                    strm_layout="account",
                ),
                current=fake_cur,  # type: ignore[arg-type]
                db=db,
            )
            assert out_prod.strm_rebuild_job_id is None
            assert out_prod.strm_prefix_url == "http://192.168.9.120:15116"
            _assert_external_intact()

            # 同步模式切换 strm_mode / strm_layout 同样跳过 cleanup 与 rebuild
            monkeypatch.setattr(app_settings, "environment", "test")
            out_sync = route_mod.patch_dl302_config(
                request=fake_req,  # type: ignore[arg-type]
                payload=DL302ConfigUpdateIn(
                    strm_mode="auto",
                    strm_layout="flat",
                ),
                current=fake_cur,  # type: ignore[arg-type]
                db=db,
            )
            assert out_sync.strm_rebuild_job_id is None
            _assert_external_intact()

            # 直接调作业队列与服务层 rebuild_dl302_strm -> 均 Fail-Closed
            assert strm_jobs.submit_strm_rebuild_job(db, trigger="config_update") is None
            rb_zero = dl302_strm.rebuild_dl302_strm(db, trigger="config_update", prune_orphans=True)
            assert rb_zero["ok"] is False
            assert rb_zero["reason"] == "no_scan_path"
            assert rb_zero["removed_files"] == 0
            _assert_external_intact()

            # 2) Case B：仅存在纯播放号 + 仅配转存目录号（0 已配 STRM 扫描路径）
            db.add_all(
                [
                    DriveAccount(
                        name="playback-only",
                        drive_type="123pan",
                        cookie="authorization=Bearer tok_pb",
                        config_json=json.dumps({}),
                        enabled=True,
                        runtime_status="active",
                    ),
                    DriveAccount(
                        name="transfer-only",
                        drive_type="123pan",
                        cookie="authorization=Bearer tok_tr",
                        config_json=json.dumps({"default_transfer_dir": "/转存目录"}),
                        enabled=True,
                        runtime_status="active",
                    ),
                ]
            )
            db.commit()

            monkeypatch.setattr(app_settings, "environment", "production")
            out_pb = route_mod.patch_dl302_config(
                request=fake_req,  # type: ignore[arg-type]
                payload=DL302ConfigUpdateIn(
                    strm_prefix_url="http://192.168.9.120:15117",
                    strm_mode="independent",
                    strm_layout="account",
                ),
                current=fake_cur,  # type: ignore[arg-type]
                db=db,
            )
            assert out_pb.strm_rebuild_job_id is None
            assert strm_jobs.submit_strm_rebuild_job(db, trigger="config_update") is None
            rb_pb = dl302_strm.rebuild_dl302_strm(db, trigger="config_update", prune_orphans=True)
            assert rb_pb["ok"] is False
            assert rb_pb["reason"] == "no_scan_path"
            assert rb_pb["skipped_accounts"] == 2
            _assert_external_intact()

            # 3) Case C：写盘引擎内核级纵深防御（0 条写入 + 无历史 manifest -> 禁删外部文件且不落空 manifest）
            w_stats = write_strm_files_streaming(
                root_dir=str(strm_root),
                mode="independent",
                entries=(),
                prune_orphans=True,
                merge_manifest=False,
                dry_run=False,
            )
            assert w_stats["removed_files"] == 0
            assert w_stats["generated_files"] == 0
            _assert_external_intact()

            # 4) Case D：仅有 TV-only 缺 Cookie 账号且为 independent/account 布局时仍绝不误删外部 KeepMe.strm
            db.add(
                DriveAccount(
                    name="quark-tv-only",
                    drive_type="quark",
                    cookie="",
                    config_json=json.dumps({"refresh_token": "tv_rt_123", "strm_scan_path": "/媒体库"}),
                    enabled=True,
                    runtime_status="active",
                )
            )
            db.commit()
            rb_tv = dl302_strm.rebuild_dl302_strm(db, trigger="config_update", prune_orphans=True)
            assert rb_tv["ok"] is True
            assert rb_tv["reason"] == "tv_only_no_cookie"
            assert rb_tv["removed_files"] == 0
            _assert_external_intact()
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_staging_b2_first_sync_no_manifest_and_unmanaged_dl2_ownership_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """STAGING-B2:
    1) 首次无有效 manifest（哪怕本轮生成 >=1 条真实 .strm 或 manifest 损坏），write/rebuild/full-sync/reconcile 均强制禁删外部目录；
    2) 已有 manifest 后二次清理/对账，仅纳入历史 manifest 的孤儿或首行确属本系统 /dl2/（及 /dl/<drive>/）归属的未纳管磁盘 .strm 可被清理，
       外部 HTTP / OpenList / CD2 / CMS / P115StrmHelper / 本地路径 / 查询串伪造 / 二进制 / 超大文件 / 软链一律保护不删、不入 .trash/、不进 manifest。
    """
    from types import SimpleNamespace

    from app.services.dl302_strm_parts.streaming_writer import write_strm_files_streaming

    # 1) 纯 URL 归属判定正反矩阵
    for owned_url in (
        "http://192.168.9.120:15116/dl2/115/Movies/A.mkv?fid=1&sig=abc",
        "https://strm.example.com/dl2/123/Movies/B.mkv",
        "http://127.0.0.1:5116/dl2/189/Movies/C.mkv",
        "http://127.0.0.1:5116/dl2/139/Movies/D.mkv",
        "http://127.0.0.1:5116/dl2/aliyun/Movies/E.mkv",
        "http://127.0.0.1:5116/dl2/quark/Movies/F.mkv",
        "http://127.0.0.1:5116/dl2/uc/Movies/G.mkv",
        "http://127.0.0.1:5116/dl2/guangya/Movies/H.mkv",
        "http://127.0.0.1:5116/dl2/cas/Movies/I.cas",
        "http://127.0.0.1:5116/dl/auto/Movies/J.mkv",
        "http://127.0.0.1:5115/dl/quark/Movies/K.mkv",
        "\ufeffhttp://127.0.0.1:5116/dl2/115/Movies/Bom.mkv\n",
    ):
        assert dl302_strm.is_cloudautostrm_owned_strm_url(owned_url) is True, owned_url

    assert (
        dl302_strm.is_cloudautostrm_owned_strm_url(
            "https://nas.example.com/cas/dl2/115/Movies/Sub.mkv",
            prefix_url="https://nas.example.com/cas",
        )
        is True
    )

    for external_url in (
        "http://external.local/video/KeepMe.mkv",
        "http://192.168.9.117:5244/d/115/Movies/OpenList.mkv",
        "http://192.168.9.117:19798/static/http/192.168.9.117:19798/False/115/CD2.mkv",
        "http://192.168.9.117:9527/cms/115/CMS.mkv",
        "http://192.168.9.117:8095/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=abc",
        "/mnt/media/Movies/Local.mkv",
        "D:\\Media\\WinLocal.mkv",
        "http://external.local/dl/video/KeepMe.mkv",
        "http://external.local/proxy?url=http://nas/dl2/115/spoof.mkv",
        "http://external.local/other/dl2/115/nested.mkv",
        "http://external.local/dl2/115/../../video/KeepMe.mkv",
        "http://external.local/dl2/115/",
        "#EXTM3U\nhttp://127.0.0.1:5116/dl2/115/a.mkv",
        "",
    ):
        assert dl302_strm.is_cloudautostrm_owned_strm_url(external_url) is False, external_url

    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    monkeypatch.setattr("app.services.drive_account_lsdir_scan.scan_is_complete", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
        lambda *_a, **_kw: SimpleNamespace(scanned_dirs=1, cached_items=1, failed_dirs=0, interrupted=False, paused=False),
    )

    eng, Sess = _make_isolated_file_db(tmp_path, "staging_b2.db")
    monkeypatch.setattr("app.db.session.SessionLocal", Sess)
    strm_root = tmp_path / "strm_staging_b2"

    # 外部未纳管文件（涵盖外部 HTTP + sidecar、OpenList、CD2、本地路径、查询串伪造、二进制、超大文件）
    ext_http = strm_root / "ExternalMovies" / "KeepMe.strm"
    ext_nfo = strm_root / "ExternalMovies" / "KeepMe.nfo"
    ext_poster = strm_root / "ExternalMovies" / "poster.jpg"
    ext_openlist = strm_root / "OpenList" / "OL.strm"
    ext_cd2 = strm_root / "CD2" / "CD2.strm"
    ext_local = strm_root / "LocalMount" / "Loc.strm"
    ext_spoof = strm_root / "SpoofQuery" / "Spoof.strm"
    ext_bin = strm_root / "ExternalMovies" / "Bin.strm"
    ext_huge = strm_root / "ExternalMovies" / "Huge.strm"
    legacy_owned_dl2 = strm_root / "LegacyOwn" / "StaleDl2.strm"

    for p in (ext_http, ext_openlist, ext_cd2, ext_local, ext_spoof, legacy_owned_dl2):
        p.parent.mkdir(parents=True, exist_ok=True)
    ext_http.write_text("http://external.local/video/KeepMe.mkv\n", encoding="utf-8")
    ext_nfo.write_text("<movie><title>KeepMe</title></movie>", encoding="utf-8")
    ext_poster.write_bytes(b"jpg-poster")
    ext_openlist.write_text("http://192.168.9.117:5244/d/115/OL.mkv\n", encoding="utf-8")
    ext_cd2.write_text("http://192.168.9.117:19798/static/http/192.168.9.117:19798/False/115/CD2.mkv\n", encoding="utf-8")
    ext_local.write_text("/mnt/media/Loc.mkv\n", encoding="utf-8")
    ext_spoof.write_text("http://external.local/proxy?u=http://nas:5116/dl2/115/x.mkv\n", encoding="utf-8")
    ext_bin.write_bytes(b"http://127.0.0.1:5116/dl2/115/\x00binary.mkv")
    ext_huge.write_text("http://127.0.0.1:5116/dl2/115/" + ("a" * 20000) + ".mkv", encoding="utf-8")
    legacy_owned_dl2.write_text("http://192.168.9.120:15116/dl2/115/Movies/StaleDl2.mkv\n", encoding="utf-8")

    external_protected = (ext_http, ext_nfo, ext_poster, ext_openlist, ext_cd2, ext_local, ext_spoof, ext_bin, ext_huge)

    def _assert_all_external_intact() -> None:
        for p in external_protected:
            assert p.is_file(), f"外部未纳管文件被误删或移走: {p}"

    try:
        with Sess() as db:
            dl302_settings.update_dl302_setting(
                db,
                payload={
                    "strm_enabled": True,
                    "strm_root_dir": str(strm_root),
                    "strm_prefix_url": "http://192.168.9.120:15116",
                    "strm_mode": "independent",
                    "strm_layout": "account",
                    "strm_auto_refresh_media": False,
                },
            )
            acc = DriveAccount(
                name="115主盘",
                drive_type="115",
                cookie="UID=1001_A1; CID=cid1; SEID=seid1",
                config_json=json.dumps({"cookie": "UID=1001_A1; CID=cid1; SEID=seid1", "strm_scan_path": "/媒体库"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.flush()
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="115",
                        parent_fid="d1",
                        fid="f1",
                        pick_code="pc1",
                        name="M1.mkv",
                        full_path="/媒体库/Movies/M1.mkv",
                        is_dir=False,
                        size=1024,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="115",
                        parent_fid="d1",
                        fid="f2",
                        pick_code="pc2",
                        name="M2.mkv",
                        full_path="/媒体库/Movies/M2.mkv",
                        is_dir=False,
                        size=2048,
                    ),
                ]
            )
            db.commit()
            acc_id = int(acc.id)

            # 2) 首次尚无 manifest 时：正式孤儿对账（含 04:17 定时巡检）必须 Fail-Closed 跳过，0 文件移入 .trash/
            rec_no_mf = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="cron.0417")
            assert rec_no_mf["ok"] is False
            assert rec_no_mf["reason"] == "no_manifest"
            assert rec_no_mf["trashed_count"] == 0
            assert not (strm_root / ".trash").exists()
            _assert_all_external_intact()
            assert legacy_owned_dl2.is_file()

            # 3) 规则 1：首次无 manifest 且本轮生成 2 条真实 .strm 时，rebuild(..., prune_orphans=True) 必须禁删！
            rb_first = dl302_strm.rebuild_dl302_strm(
                db,
                trigger="config_update",
                prune_orphans=True,
                skip_post_hooks=True,
            )
            assert rb_first["ok"] is True
            assert rb_first["added_files"] == 2
            assert rb_first["removed_files"] == 0
            assert rb_first["prune_downgraded_reason"] == "first_sync_no_manifest"
            _assert_all_external_intact()
            # 首次无 manifest 连历史遗留 /dl2/ 文件也不删，等待建立首份清单后下一轮再由规则 2 判定
            assert legacy_owned_dl2.is_file()
            manifest_file = strm_root / f"{dl302_strm._MANIFEST_PREFIX}independent.json"
            assert manifest_file.is_file()
            manifest_items = json.loads(manifest_file.read_text(encoding="utf-8"))
            assert sorted(manifest_items) == ["115主盘/Movies/M1.strm", "115主盘/Movies/M2.strm"]

            # 4) 损坏 manifest 纵深边界：不能触发删盘，0 条输入时不得覆写为 []
            corrupt_root = tmp_path / "strm_corrupt_mf"
            corrupt_ext = corrupt_root / "External" / "Keep.strm"
            corrupt_ext.parent.mkdir(parents=True, exist_ok=True)
            corrupt_ext.write_text("http://external.local/video/Keep.mkv\n", encoding="utf-8")
            corrupt_mf = corrupt_root / f"{dl302_strm._MANIFEST_PREFIX}independent.json"
            corrupt_mf.write_text("{corrupt-json", encoding="utf-8")
            w_corrupt = write_strm_files_streaming(
                root_dir=str(corrupt_root),
                mode="independent",
                entries=(),
                prune_orphans=True,
                merge_manifest=False,
                dry_run=False,
            )
            assert w_corrupt["removed_files"] == 0
            assert w_corrupt["prune_downgraded_reason"] == "first_sync_no_manifest"
            assert corrupt_ext.is_file()
            assert corrupt_mf.read_text(encoding="utf-8") == "{corrupt-json"

            # 5) 规则 2：已有有效 manifest 后，云端删除 M2.mkv 再执行 full + prune_orphans=True
            db.query(DriveAccountLsdirCache).filter(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.fid == "f2",
            ).delete()
            db.commit()

            sync_second = dl302_strm.run_strm_sync(
                db,
                mode="full",
                refresh_first=True,
                prune_orphans=True,
                trigger="test.staging_b2",
            )
            assert sync_second["ok"] is True
            assert sync_second["prune_orphans"] is True
            assert sync_second["prune_downgraded_reason"] is None
            # 仅清理 2 个真孤儿：manifest 已纳管的 M2.strm + 未纳管但确属 /dl2/115/ 的 StaleDl2.strm
            assert sync_second["pruned"] == 2
            assert sync_second["skipped_unmanaged_external"] == 7
            assert (strm_root / "115主盘" / "Movies" / "M1.strm").is_file()
            assert not (strm_root / "115主盘" / "Movies" / "M2.strm").exists()
            assert not legacy_owned_dl2.exists()
            _assert_all_external_intact()
            manifest_after = json.loads(manifest_file.read_text(encoding="utf-8"))
            assert manifest_after == ["115主盘/Movies/M1.strm"]

            # 6) 规则 2 同步覆盖 reconcile_orphan_strm_files（dry_run=True & dry_run=False）：
            # 再放入 1 个未纳管 /dl2/115/ 孤儿，确认仅回收它，全部外部 .strm 零误判、零进 .trash/
            owned_orphan = strm_root / "OwnedOrphan" / "Dead.strm"
            owned_orphan.parent.mkdir(parents=True, exist_ok=True)
            owned_orphan.write_text("http://192.168.9.120:15116/dl2/115/Movies/Dead.mkv\n", encoding="utf-8")

            rec_dry = dl302_strm.reconcile_orphan_strm_files(db, dry_run=True, trigger="manual")
            assert rec_dry["ok"] is True
            assert rec_dry["orphan_count"] == 1
            assert rec_dry["orphans"] == ["OwnedOrphan/Dead.strm"]
            assert rec_dry["skipped_unmanaged_external"] == 7

            rec_exec = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="cron.0417")
            assert rec_exec["ok"] is True
            assert rec_exec["orphan_count"] == 1
            assert rec_exec["trashed_count"] == 1
            assert rec_exec["skipped_unmanaged_external"] == 7
            assert not owned_orphan.exists()
            assert len(list((strm_root / ".trash").rglob("Dead.strm"))) == 1
            _assert_all_external_intact()
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()


def test_v2574_pan123_ls_dir_full_pagination_beyond_500_and_loop_guards():
    """v2.57.4: 123 云盘 Web ls_dir 完整翻页（突破 500 截断）：
    1) Next='0' 跨 8 页（735 项 > 500）直至 Next='-1'，校验 limit='100'、Page=1..8 与 OpenList 协议参数；
    2) Next='1' 连续重复不误判游标停滞而在第 2 页提前截断；
    3) Next='' 缺失时按 Total=250 翻完 3 页；
    4) 服务端忽略 Page 重复返回第 1 页时，added_in_page==0 护栏安全终止无死循环；
    5) 单页缺 Next/Total 且条目 < 100 时单次请求直接结束。
    """
    from unittest.mock import patch

    from app.extensions.adapters.pan123_adapter import Pan123Adapter

    adapter = Pan123Adapter(cookie="", no_login=True)

    # 1) 模拟 123 云盘真实 735 目录（8 页 × 100/页，前 7 页 Next='0'，末页 Next='-1'）
    calls_735: list[dict] = []

    def _fake_735(method, path, *, params=None, **kwargs):
        p = dict(params or {})
        calls_735.append(p)
        page = int(p["Page"])
        start = (page - 1) * 100
        end = min(start + 100, 735)
        batch = [
            {"FileId": 10000 + idx, "FileName": f"Movie_{idx:04d}", "Type": 1, "Size": 0}
            for idx in range(start, end)
        ]
        return {
            "code": 0,
            "data": {
                "Total": 735,
                "Next": "-1" if end >= 735 else "0",
                "InfoList": batch,
            },
        }

    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_request", side_effect=_fake_735),
    ):
        res = adapter.ls_dir("8888")
    assert res["code"] == 0
    assert len(res["data"]["list"]) == 735
    assert res["metadata"]["_total"] == 735
    assert len(calls_735) == 8
    assert [c["Page"] for c in calls_735] == [str(i) for i in range(1, 9)]
    assert all(c["limit"] == "100" for c in calls_735)
    assert all(c["next"] == "0" for c in calls_735)
    assert all(c["event"] == "homeListFile" and c["operateType"] == "4" and c["inDirectSpace"] == "false" for c in calls_735)

    # 2) Next='1' 在第 1、2 页重复返回，不可误判 next_val==next_cursor 而在第 2 页截断
    calls_flag: list[dict] = []

    def _fake_flag(method, path, *, params=None, **kwargs):
        p = dict(params or {})
        calls_flag.append(p)
        page = int(p["Page"])
        return {
            "code": 0,
            "data": {
                "Next": "-1" if page == 3 else "1",
                "InfoList": [{"FileId": page * 100 + i, "FileName": f"f_{page}_{i}.mkv", "Type": 0, "Size": 10} for i in range(2)],
            },
        }

    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_request", side_effect=_fake_flag),
    ):
        res_flag = adapter.ls_dir("0")
    assert res_flag["code"] == 0
    assert len(res_flag["data"]["list"]) == 6
    assert [c["Page"] for c in calls_flag] == ["1", "2", "3"]

    # 3) Next='' 但返回 Total=250，翻完 3 页
    def _fake_empty_next(method, path, *, params=None, **kwargs):
        page = int((params or {})["Page"])
        start = (page - 1) * 100
        end = min(start + 100, 250)
        return {
            "code": 0,
            "data": {
                "Total": 250,
                "Next": "",
                "InfoList": [{"FileId": 20000 + i, "FileName": f"d_{i}", "Type": 1, "Size": 0} for i in range(start, end)],
            },
        }

    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_request", side_effect=_fake_empty_next),
    ):
        res_empty = adapter.ls_dir("0")
    assert res_empty["code"] == 0
    assert len(res_empty["data"]["list"]) == 250

    # 4) 服务端忽略 Page 反复吐相同 FileId + Next='0'：第 2 页 added_in_page==0 安全退出
    loop_calls = 0

    def _fake_stuck(method, path, *, params=None, **kwargs):
        nonlocal loop_calls
        loop_calls += 1
        return {
            "code": 0,
            "data": {
                "Next": "0",
                "InfoList": [{"FileId": 999, "FileName": "dup.mkv", "Type": 0, "Size": 10}],
            },
        }

    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_request", side_effect=_fake_stuck),
    ):
        res_stuck = adapter.ls_dir("0")
    assert res_stuck["code"] == 0
    assert len(res_stuck["data"]["list"]) == 1
    assert loop_calls == 2

    # 5) 单页省略 Next/Total 且条目 < 100：单次调用直接结束
    single_calls = 0

    def _fake_single(method, path, *, params=None, **kwargs):
        nonlocal single_calls
        single_calls += 1
        return {
            "code": 0,
            "data": {
                "InfoList": [{"FileId": 42, "FileName": "only.mkv", "Type": 0, "Size": 10}],
            },
        }

    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(adapter, "_request", side_effect=_fake_single),
    ):
        res_single = adapter.ls_dir("0")
    assert res_single["code"] == 0
    assert len(res_single["data"]["list"]) == 1
    assert single_calls == 1


def test_v2574_peer_adapters_ls_dir_pagination_hardening():
    """v2.57.4: 横向加固 UC / Quark / 115 Web / Guangya 的 ls_dir 分页与防截断/防死循环护栏。"""
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.adapters.guangya_adapter import GuangyaAdapter
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.extensions.adapters.uc_adapter import UCAdapter

    # 1) UCAdapter: metadata 缺 _total（默认为 0）时，满 1000 条第 1 页后继续拉取第 2 页，不静默截断
    uc = UCAdapter(cookie="k=v", no_login=True)

    def _fake_uc_send(method, url, *, params=None, **kw):
        page = int((params or {}).get("_page") or 1)
        if page == 1:
            batch = [{"fid": f"u1_{i}", "file_name": f"f{i}.mkv"} for i in range(1000)]
        else:
            batch = [{"fid": f"u2_{i}", "file_name": f"g{i}.mkv"} for i in range(20)]
        return SimpleNamespace(json=lambda: {"code": 0, "data": {"list": batch}, "metadata": {}})

    with patch.object(uc, "_send_request", side_effect=_fake_uc_send):
        res_uc = uc.ls_dir("0")
    assert res_uc["code"] == 0
    assert len(res_uc["data"]["list"]) == 1020

    # 2) QuarkAdapter: 缺 metadata 不抛 KeyError，且正确翻完第 2 页
    qk = QuarkAdapter(cookie="__puus=test", no_login=True)

    def _fake_qk_send(method, url, *, params=None, **kw):
        page = int((params or {}).get("_page") or 1)
        if page == 1:
            batch = [{"fid": f"q1_{i}", "file_name": f"f{i}.mkv"} for i in range(1000)]
        else:
            batch = [{"fid": f"q2_{i}", "file_name": f"g{i}.mkv"} for i in range(15)]
        return SimpleNamespace(json=lambda: {"code": 0, "data": {"list": batch}})

    with patch.object(qk, "_send_request", side_effect=_fake_qk_send):
        res_qk = qk.ls_dir("0")
    assert res_qk["code"] == 0
    assert len(res_qk["data"]["list"]) == 1015

    # 3) Cloud115Adapter Web: 服务端单页实际只返 500 (< limit=1150) 但 count=750，按实返条数推进 offset 拉全 750 条
    c115 = Cloud115Adapter(cookie="UID=1; CID=2; SEID=3", no_login=True)
    offsets: list[int] = []

    def _fake_115_req(session, method, url, *, params=None, **kw):
        off = int((params or {}).get("offset") or 0)
        offsets.append(off)
        if off == 0:
            batch = [{"fid": str(1000 + i), "n": f"m{i}.mkv", "s": 100} for i in range(500)]
        elif off == 500:
            batch = [{"fid": str(1500 + i), "n": f"m{500 + i}.mkv", "s": 100} for i in range(250)]
        else:
            batch = []
        return SimpleNamespace(json=lambda: {"state": True, "count": 750, "data": batch})

    with patch.object(c115, "_request", side_effect=_fake_115_req):
        res_115 = c115.ls_dir("0")
    assert res_115["code"] == 0
    assert len(res_115["data"]["list"]) == 750
    assert offsets == [0, 500]

    # 4) GuangyaAdapter: 服务端重复吐同一页 50 条时在第 2 页去重停止，不死循环跑到 500 页
    gy = GuangyaAdapter(cookie="", no_login=True)
    gy_calls = 0

    def _fake_gy_fs(parent_id=None, page=0, page_size=50):
        nonlocal gy_calls
        gy_calls += 1
        return {
            "code": 0,
            "data": {"list": [{"fileId": f"g_{i}", "fileName": f"f{i}.mkv", "isFolder": False} for i in range(50)]},
        }

    with patch.object(gy._client, "fs_files", side_effect=_fake_gy_fs):
        gy_items = gy._list_fs_items(None)
    assert len(gy_items) == 50
    assert gy_calls == 2


def test_v2574_audit_f_m01_to_f_m04_pagination_and_file_manager_timestamps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """复审收口 F-M01 ~ F-M04：
    - F-M01: QuarkAdapter 上游返回 data=None 不抛 TypeError；
    - F-M02: Aliyun(v3 & OpenAPI) / Xunlei / Cloud139 循环游标或重复页立即终止，绝不空转 500–1000 次；
    - F-M03: Cloud115Adapter._ls_dir_openapi 同步服务端限页(100 < limit=200)推进 offset 拉全并防重复页死循环；
    - F-M04: _parse_remote_datetime 拒收 0/'0'/-1 防 1970 污染、115 无时区 CST t 串对齐 UTC 零 +8h 偏移，
             以及 file_manager 实时刷目录保留云端真实 updated_at_remote（不被 now 覆写）且本地搜索返回真实 mtime。
    """
    from datetime import datetime, timezone
    import time
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.extensions.adapters.aliyun_adapter import AliyunAdapter, AliyunToken
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.extensions.adapters.xunlei_adapter import XunleiAdapter
    from app.services import file_manager
    from app.services.drive_account_lsdir_cache import _parse_remote_datetime

    # F-M01 + v2.58.0 F-B04: Quark data=None 不抛 TypeError，且 Fail-Closed 标为 protocol_drift（不伪装合法空目录）
    from app.extensions.runtime.drive_op import ProtocolDriftError
    from app.services.lsdir_engine.cliff_guard import extract_listing_items_strict

    qk = QuarkAdapter(cookie="__puus=test", no_login=True)
    with patch.object(qk, "_send_request", return_value=SimpleNamespace(json=lambda: {"code": 0, "data": None})):
        res_qk_null = qk.ls_dir("0")
    assert res_qk_null["code"] != 0
    assert res_qk_null.get("protocol_drift") is True
    with pytest.raises(ProtocolDriftError):
        extract_listing_items_strict("ls_dir", res_qk_null, drive_type="quark", channel="web")

    # F-M02 (1): Aliyun OpenAPI 循环游标 m1 -> m2 -> m1 在第 3 页前停止（不空转 500 次）
    ali = AliyunAdapter(config={"open_access_token": "tok"}, no_login=True)
    ali._token = AliyunToken({"access_token": "web_tok", "refresh_token": "r", "default_drive_id": "drv1", "expires_in": 3600})
    ali_open_calls = 0

    def _fake_ali_open(method, url, **kw):
        nonlocal ali_open_calls
        ali_open_calls += 1
        mk = (kw.get("json") or {}).get("marker") or ""
        if mk == "":
            return SimpleNamespace(status_code=200, json=lambda: {"items": [{"file_id": "a1", "name": "A.mkv", "type": "file"}], "next_marker": "m1"})
        if mk == "m1":
            return SimpleNamespace(status_code=200, json=lambda: {"items": [{"file_id": "a2", "name": "B.mkv", "type": "file"}], "next_marker": "m2"})
        return SimpleNamespace(status_code=200, json=lambda: {"items": [{"file_id": "a3", "name": "C.mkv", "type": "file"}], "next_marker": "m1"})

    with (
        patch.object(ali, "_ensure_token_valid", return_value=True),
        patch.object(ali, "_request_with_retry", side_effect=_fake_ali_open),
    ):
        res_ali_open = ali.ls_dir("0")
    assert res_ali_open["code"] == 0
    assert len(res_ali_open["data"]["list"]) == 3
    assert ali_open_calls == 3

    # F-M02 (2): Aliyun v3 重复页（非空 items 但全重复 + 不同 next_marker）在第 2 页即终止
    ali_v3 = AliyunAdapter(config={}, no_login=True)
    ali_v3._token = AliyunToken({"access_token": "web_tok", "refresh_token": "r", "default_drive_id": "drv1", "expires_in": 3600})
    ali_v3_calls = 0

    def _fake_ali_v3(method, url, body=None, **kw):
        nonlocal ali_v3_calls
        ali_v3_calls += 1
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"items": [{"file_id": "dup1", "name": "Dup.mkv", "type": "file"}], "next_marker": f"m_{ali_v3_calls}"},
        )

    with (
        patch.object(ali_v3, "_ensure_token_valid", return_value=True),
        patch.object(ali_v3, "_request", side_effect=_fake_ali_v3),
        patch.object(ali_v3, "_check_response", side_effect=lambda r: r.json()),
    ):
        res_ali_v3 = ali_v3.ls_dir("0")
    assert res_ali_v3["code"] == 0
    assert len(res_ali_v3["data"]["list"]) == 1
    assert ali_v3_calls == 2

    # F-M02 (3): Xunlei 循环 token 与重复页立即终止
    xl = XunleiAdapter(config={}, no_login=True)
    xl_calls = 0

    def _fake_xl_req(method, url, params=None, **kw):
        nonlocal xl_calls
        xl_calls += 1
        return {
            "files": [{"id": "x1", "name": "X.mkv", "kind": "drive#file", "size": "10"}],
            "next_page_token": f"tok_{xl_calls}",
        }

    with (
        patch.object(xl, "_ensure_tokens_valid", return_value=True),
        patch.object(xl, "_request", side_effect=_fake_xl_req),
        patch.object(xl, "_has_error", return_value=False),
    ):
        res_xl = xl.ls_dir("0")
    assert res_xl["code"] == 0
    assert len(res_xl["data"]["list"]) == 1
    assert xl_calls == 2

    # F-M02 (4): Cloud139 循环游标 c1 -> c2 -> c1 立即终止
    c139 = Cloud139Adapter.__new__(Cloud139Adapter)
    c139._parse_timestamp = lambda v: 0
    c139_calls = 0

    def _fake_139_list(parent_file_id, cursor=None):
        nonlocal c139_calls
        c139_calls += 1
        if cursor is None:
            return {"items": [{"fileId": "d1", "name": "A.mkv", "fileType": 1, "size": 10}], "nextPageCursor": "c1"}
        if cursor == "c1":
            return {"items": [{"fileId": "d2", "name": "B.mkv", "fileType": 1, "size": 10}], "nextPageCursor": "c2"}
        return {"items": [{"fileId": "d3", "name": "C.mkv", "fileType": 1, "size": 10}], "nextPageCursor": "c1"}

    c139._list_disk_dir = _fake_139_list
    res_139 = c139.ls_dir("/")
    assert res_139["code"] == 0
    assert len(res_139["data"]["list"]) == 3
    assert c139_calls == 3

    # F-M03: Cloud115Adapter._ls_dir_openapi 服务端单页限返回 100 (< limit=200) 但 count=250 时推进 offset 拉全 250 项
    c115_open = Cloud115Adapter(
        config={"open_access_token": "tok_open", "open_token_expires_at": int(time.time()) + 3600},
        no_login=True,
    )
    open_offsets: list[int] = []

    def _fake_115_open(session, method, url, *, params=None, **kw):
        off = int((params or {}).get("offset") or 0)
        open_offsets.append(off)
        if off == 0:
            batch = [{"fid": str(5000 + i), "fn": f"o{i}.mkv", "fc": "1", "fs": 10} for i in range(100)]
        elif off == 100:
            batch = [{"fid": str(5100 + i), "fn": f"o{100 + i}.mkv", "fc": "1", "fs": 10} for i in range(100)]
        elif off == 200:
            batch = [{"fid": str(5200 + i), "fn": f"o{200 + i}.mkv", "fc": "1", "fs": 10} for i in range(50)]
        else:
            batch = []
        return SimpleNamespace(status_code=200, json=lambda: {"state": True, "count": 250, "data": batch})

    with patch.object(c115_open, "_request", side_effect=_fake_115_open):
        res_115_open = c115_open.ls_dir("0")
    assert res_115_open["code"] == 0
    assert len(res_115_open["data"]["list"]) == 250
    assert open_offsets == [0, 100, 200]

    # F-M04 (1): _parse_remote_datetime 拒收 0 / "0" / -1 / "-1"，绝不落库 1970-01-01
    assert _parse_remote_datetime(0) is None
    assert _parse_remote_datetime("0") is None
    assert _parse_remote_datetime(-1) is None
    assert _parse_remote_datetime("-1") is None
    assert _parse_remote_datetime(False) is None

    # F-M04 (2): 115 无时区 CST t 串与 Unix 秒 te 精确对齐 UTC（零 +8h 排序偏移）
    # 2026-12-08 15:00:00 CST == 2026-12-08 07:00:00 UTC == 1796713200
    expected_ms = int(datetime(2026, 12, 8, 7, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    dir_row = c115_open._convert_dir_item({"cid": "10", "n": "FolderA", "t": "2026-12-08 15:00:00"})
    file_row = c115_open._convert_dir_item({"fid": "11", "n": "MovieA.mkv", "s": 100, "te": str(expected_ms // 1000)})
    open_dir_row = c115_open._convert_open_dir_item({"cid": "12", "fn": "FolderB", "fc": "0", "t": "2026-12-08 15:00:00"})
    assert dir_row["updated_at"] == expected_ms
    assert file_row["updated_at"] == expected_ms
    assert open_dir_row["updated_at"] == expected_ms
    assert c115_open._convert_dir_item({"cid": "13", "n": "ZeroTime", "t": "0"})["updated_at"] == 0

    # F-M04 (3): file_manager 实时刷新云盘目录保留真实 updated_at_remote，且本地搜索返回真实 mtime
    eng, Sess = _make_isolated_file_db(tmp_path, "fm_ts.db")
    try:
        with Sess() as db:
            acc = DriveAccount(
                name="115测试",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()
            acc_id = int(acc.id)

            class _FakeFmAdapter:
                def ls_dir(self, fid, max_items=0):
                    return {
                        "code": 0,
                        "data": {
                            "list": [
                                {"fid": "d_old", "file_name": "OldDir", "dir": True, "size": 0, "updated_at": 1700000000},
                                {"fid": "d_zero", "file_name": "ZeroDir", "dir": True, "size": 0, "updated_at": 0},
                            ]
                        },
                    }

            monkeypatch.setattr(file_manager, "resolve_write_adapter", lambda *_a, **_kw: (_FakeFmAdapter(), "115测试"))
            monkeypatch.setattr(file_manager, "find_overlapping_active_writes", lambda *_a, **_kw: [])
            res_browse = file_manager.browse_storage_dir(db, source_key=f"cloud:{acc_id}", path="/", refresh=True)
            by_name = {it["name"]: it for it in res_browse["items"]}
            assert by_name["OldDir"]["updated_at"] == "2023-11-14T22:13:20Z"
            # updated_at=0 不落库为 1970-01-01，而是兜底显示 scanned_at(now) 且 DB updated_at_remote 为 None
            assert not str(by_name["ZeroDir"]["updated_at"]).startswith("1970-")
            cached_old = db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.full_path == "/OldDir",
                )
            ).scalar_one()
            cached_zero = db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.full_path == "/ZeroDir",
                )
            ).scalar_one()
            assert cached_old.updated_at_remote == datetime(2023, 11, 14, 22, 13, 20)
            assert cached_zero.updated_at_remote is None

            # 本地搜索返回目录和文件的真实 mtime
            local_root = tmp_path / "local_media"
            sub = local_root / "AlphaDir"
            sub.mkdir(parents=True)
            f = sub / "AlphaMovie.mkv"
            f.write_bytes(b"abc")
            monkeypatch.setattr(
                file_manager,
                "list_storage_sources",
                lambda _db: {"sources": [{"source_key": "local:demo", "storage_kind": "local", "root_path": str(local_root)}]},
            )
            search_res = file_manager.search_storage_files(db, source_key="local:demo", path=str(local_root), q="Alpha")
            assert len(search_res["items"]) == 2
            assert all(it["updated_at"] and it["updated_at"].endswith("Z") for it in search_res["items"])
    finally:
        eng.dispose()


def test_v2575_multi_account_partial_busy_scan_no_false_green(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """v2.57.5: 多网盘新增首扫伪绿根治回归测试：
    账号 A 正常扫出文件，新增账号 B 命中 DriveAccountLsdirScanBusyError（后台首扫占锁超时）且仅留半截缓存：
    1) integrity.complete 必须为 False 且 integrity.refresh_errors 含账号 B 后台扫盘明确提示；
    2) prune_orphans 强制降级为 False、prune_downgraded_reason == 'partial_refresh_incomplete' 且不删存量孤儿；
    3) 返回 message 显式包含告警提示与重新全量同步引导，绝不静默伪绿。
    """
    from types import SimpleNamespace

    from app.db import session as db_session_mod
    from app.services import drive_account_lsdir_scan
    from app.services.background_jobs import background_job_manager

    monkeypatch.setenv("XXM_TESTING", "1")
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    eng, Sess = _make_isolated_file_db(tmp_path, "multi_busy.db")
    monkeypatch.setattr(db_session_mod, "SessionLocal", Sess)
    monkeypatch.setattr("app.services.dl302_settings.validate_strm_root_dir", lambda p: str(p))
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.scan_is_complete",
        lambda *_a, **kw: not bool(kw.get("refresh_errors")),
    )
    monkeypatch.setattr(drive_account_lsdir_scan, "is_account_scan_running", lambda _aid: False)

    strm_root = tmp_path / "strm_multi_busy"
    strm_root.mkdir(parents=True, exist_ok=True)
    # 预先放置存量 manifest 与一个孤儿 .strm，验证半截刷新必须保护禁删孤儿
    orphan_rel = "115存量盘/Movies/OldOrphan.strm"
    orphan_file = strm_root / orphan_rel
    orphan_file.parent.mkdir(parents=True, exist_ok=True)
    orphan_file.write_text("http://127.0.0.1:5116/dl2/115/Movies/OldOrphan.mkv\n", encoding="utf-8")
    (strm_root / ".dl302_strm_manifest_independent.json").write_text(
        json.dumps([orphan_rel], ensure_ascii=False),
        encoding="utf-8",
    )

    try:
        with Sess() as db:
            st = dl302_settings.get_or_create_dl302_setting(db)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    dl302_settings.DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                    dl302_settings.DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                    dl302_settings.DL302_STRM_MODE_KEY: "independent",
                    dl302_settings.DL302_STRM_LAYOUT_KEY: "account",
                    dl302_settings.DL302_DL2_STRM_DRIVES_KEY: "115,123pan",
                }
            )
            acc_a = DriveAccount(
                name="115存量盘",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                config_json=json.dumps({"strm_scan_path": "/Movies"}),
                enabled=True,
                runtime_status="active",
            )
            acc_b = DriveAccount(
                name="123新增盘",
                drive_type="123pan",
                cookie="authorization=Bearer tok_b",
                config_json=json.dumps({"strm_scan_path": "/Movies"}),
                enabled=True,
                runtime_status="active",
            )
            db.add_all([acc_a, acc_b])
            db.flush()
            acc_a_id = int(acc_a.id)
            acc_b_id = int(acc_b.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc_a_id,
                        drive_type="115",
                        parent_fid="0",
                        fid="da_root",
                        name="Movies",
                        full_path="/Movies",
                        is_dir=True,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_a_id,
                        drive_type="115",
                        parent_fid="da_root",
                        fid="fa_1",
                        name="A1.mkv",
                        full_path="/Movies/A1.mkv",
                        is_dir=False,
                        size=1024 * 1024,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_b_id,
                        drive_type="123pan",
                        parent_fid="0",
                        fid="db_root",
                        name="Movies",
                        full_path="/Movies",
                        is_dir=True,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_b_id,
                        drive_type="123pan",
                        parent_fid="db_root",
                        fid="fb_1",
                        name="B_partial.mkv",
                        full_path="/Movies/B_partial.mkv",
                        is_dir=False,
                        size=2 * 1024 * 1024,
                    ),
                ]
            )
            db.commit()

            def _fake_refresh(account_id: int, **kw):
                if int(account_id) == acc_b_id:
                    raise drive_account_lsdir_scan.DriveAccountLsdirScanBusyError(
                        account_id=acc_b_id,
                        savepath=str(kw.get("savepath") or "/Movies"),
                        pending_dirs=42,
                        waited=60.0,
                    )
                return SimpleNamespace(
                    scanned_dirs=2,
                    cached_items=1,
                    pending_dirs=0,
                    paused=False,
                    failed_dirs=0,
                    recovered_failed_dirs=0,
                    failed_dir_paths=(),
                )

            monkeypatch.setattr(drive_account_lsdir_scan, "refresh_drive_account_lsdir_paths", _fake_refresh)

            res = dl302_strm.run_strm_sync(
                db,
                mode="full",
                refresh_first=True,
                prune_orphans=True,
                trigger="test.multi_busy",
            )
            assert res["ok"] is True
            assert res["failed_dirs"] == 0
            assert res["integrity"]["complete"] is False
            assert len(res["integrity"]["refresh_errors"]) == 1
            assert "123新增盘" in res["integrity"]["refresh_errors"][0]
            assert "后台扫盘" in res["integrity"]["refresh_errors"][0]
            assert res["prune_orphans"] is False
            assert res["prune_downgraded_reason"] == "partial_refresh_incomplete"
            assert "警告" in res["message"]
            assert "123新增盘" in res["message"]
            assert "重新全量同步" in res["message"]
            # 存量孤儿被完整保护，绝不误删
            assert orphan_file.is_file()
    finally:
        background_job_manager.wait_idle(timeout_seconds=3.0, include_ephemeral=True)
        eng.dispose()








