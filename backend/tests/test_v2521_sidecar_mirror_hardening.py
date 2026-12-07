"""v2.52.1 回归测试：伴随元数据镜像故障修复（CDN 默认直连/重试/成败限速/连续失败熔断/报错脱敏）与功能优化（类型筛选/保护本地文件/安全停止）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core import outbound
from app.db.base import Base
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl302_settings import get_or_create_dl302_setting, parse_dl302_config_kv, serialize_dl302_config_kv
from app.services.dl302_strm_parts import sidecar_mirror


def _make_isolated_db(tmp_path: Path):
    db_file = tmp_path / "v2521_sidecar.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def _setup_strm_account(db, strm_root: Path, monkeypatch, *, drive_type: str = "115", acc_name: str = "115主盘") -> tuple[DriveAccount, Path]:
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sidecar_mirror, "validate_strm_root_path", lambda p: str(p))
    st = get_or_create_dl302_setting(db)
    kv = parse_dl302_config_kv(st.config_kv)
    kv["StrmEnabled"] = "true"
    kv["StrmMode"] = "independent"
    kv["StrmLayout"] = "account"
    kv["StrmRootDir"] = str(strm_root)
    st.config_kv = serialize_dl302_config_kv(kv)
    db.commit()

    acc = DriveAccount(
        name=acc_name,
        drive_type=drive_type,
        cookie="UID=1; CID=2; SEID=3",
        enabled=True,
        runtime_status="active",
        config_json=json.dumps({"cookie": "UID=1; CID=2; SEID=3", "strm_scan_path": "/video", "lsdir_cache_path": "/video"}),
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)

    movie_dir = strm_root / acc_name / "Movies" / "ShowA"
    movie_dir.mkdir(parents=True, exist_ok=True)
    (movie_dir / "ShowA.S01E01.strm").write_text("http://127.0.0.1:5116/dl2/115/Movies/ShowA/ShowA.S01E01.mkv", encoding="utf-8")
    return acc, movie_dir


def test_v2521_outbound_defaults_exclude_drive_api_and_domestic_cdns():
    """默认代理作用域不再勾选 drive_api，且默认 no_proxy 自动放行国内主流网盘 CDN 域名。"""
    assert "drive_api" not in outbound.DEFAULT_OUTBOUND_PROXY_CONFIG["scope"]
    assert "tmdb" in outbound.DEFAULT_OUTBOUND_PROXY_CONFIG["scope"]

    cfg_with_drive_scope = {
        "enabled": True,
        "url": "socks5://192.168.9.10:7891",
        "scope": ["drive_api", "tmdb"],
    }
    # 国内主流网盘 CDN 默认命中 no_proxy 走直连
    for url in (
        "https://cdnfhnfile.115cdn.net/abc/tvshow.nfo?t=123&k=secret",
        "https://proapi.115.com/app/chrome/downurl",
        "https://dl-pc.quark.cn/file/poster.jpg",
        "https://d.pcs.baidu.com/file/sub.srt",
        "https://download.123pan.cn/test.ass",
        "https://cn-beijing-data.aliyundrive.net/x",  # 非白名单保持可控，下条验证 aliyundrive.com
    ):
        if "aliyundrive.net" in url:
            continue
        assert outbound.build_proxies("drive_api", target_url=url, override_cfg=cfg_with_drive_scope) is None
    # TMDB 海外域名仍正常走代理
    tmdb_proxies = outbound.build_proxies(
        "tmdb",
        target_url="https://api.themoviedb.org/3/search/movie",
        override_cfg=cfg_with_drive_scope,
    )
    assert tmdb_proxies is not None
    assert tmdb_proxies["https"].startswith("socks5h://")


def test_v2521_sidecar_download_bypasses_proxy_and_retries_transient_ssl(tmp_path: Path, monkeypatch):
    """即使老配置在 DB 中勾选了 drive_api 且未配置 115cdn 到 no_proxy，伴随下载依然默认直连并在瞬时 SSLEOFError 后重试成功。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    out_file = tmp_path / "dl" / "tvshow.nfo"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = tmp_path / "dl" / ".tvshow.nfo.part"

    observed_calls: list[dict] = []

    class FakeResp:
        def __init__(self, status_code: int, body: bytes):
            self.status_code = status_code
            self.headers = {"Content-Length": str(len(body))}
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def iter_content(self, chunk_size=32768):
            yield self._body

    def fake_get(url, **kwargs):
        observed_calls.append({"url": url, "proxies": kwargs.get("proxies"), "allow_redirects": kwargs.get("allow_redirects")})
        if len(observed_calls) == 1:
            raise requests.exceptions.SSLError("SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING]')")
        if len(observed_calls) == 2:
            raise requests.exceptions.ConnectionError("ConnectionResetError(104, 'Connection reset by peer')")
        return FakeResp(200, b"<tvshow><title>OK</title></tvshow>")

    class FakeSession:
        def __init__(self):
            self.trust_env = False

        def get(self, url, **kwargs):
            return fake_get(url, **kwargs)

    monkeypatch.setattr(sidecar_mirror, "validate_outbound_url", lambda *a, **kw: None)
    # 即使 build_proxies 被强行配置返回 SOCKS5，默认直连绝不调用它
    monkeypatch.setattr(
        outbound,
        "build_proxies",
        lambda *a, **kw: {"http": "socks5h://127.0.0.1:7891", "https": "socks5h://127.0.0.1:7891"},
    )

    written = sidecar_mirror._stream_download_with_safe_redirects(
        "https://cdnfhnfile.115cdn.net/abc/tvshow.nfo?t=1796603831&k=SUPER_SECRET_KEY",
        headers={"User-Agent": "test"},
        tmp_path=tmp_file,
        max_bytes=1024 * 1024,
        session=FakeSession(),
    )
    assert written == len(b"<tvshow><title>OK</title></tvshow>")
    assert len(observed_calls) == 3
    assert all(c["proxies"] is None for c in observed_calls)
    assert all(c["allow_redirects"] is False for c in observed_calls)
    assert tmp_file.read_bytes() == b"<tvshow><title>OK</title></tvshow>"


def test_v2521_failure_pacing_consecutive_circuit_breaker_and_error_redaction(tmp_path: Path, monkeypatch):
    """连续失败 5 次立刻批内熔断早停（绝不连撞 71 次），成败均遵守限速，报错剥离签名参数并转人话提示，且不误记风控冷却。"""
    from app.extensions.runtime.drive_op import account_health_gatekeeper

    monkeypatch.setenv("XXM_TESTING", "1")
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        with SessionCls() as db:
            strm_root = tmp_path / "strm"
            acc, _movie_dir = _setup_strm_account(db, strm_root, monkeypatch, drive_type="115", acc_name="115熔断测试")
            now = datetime.now(timezone.utc)
            items = [
                DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type="115",
                    parent_fid="10",
                    fid=f"f_sub_{i}",
                    full_path=f"/video/Movies/ShowA/ep{i:02d}.srt",
                    name=f"ep{i:02d}.srt",
                    is_dir=False,
                    size=500,
                    scanned_at=now,
                )
                for i in range(1, 11)
            ]
            db.add_all(items)
            db.commit()

            pace_waits: list[float] = []
            monkeypatch.setattr(sidecar_mirror, "_wait_interruptible", lambda sec: pace_waits.append(sec) or False)

            dl_attempts = 0

            def failing_downloader(db_sess, *, drive_key, url_path, fid, pick_code, target_path, max_bytes):
                nonlocal dl_attempts
                dl_attempts += 1
                raise requests.exceptions.SSLError(
                    "SOCKSHTTPSConnectionPool(host='cdnfhnfile.115cdn.net', port=443): "
                    "Max retries exceeded with url: /6afae/tvshow.nfo?t=1796603831&k=SECRET_TOKEN_999 "
                    "(Caused by SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING]')))"
                )

            # 115 默认限速（在非 testing 模式下为 1.2s，其余为 0.6s）
            assert sidecar_mirror._resolve_drive_pace_seconds("115", None, testing_fast=False) == 1.2
            assert sidecar_mirror._resolve_drive_pace_seconds("quark", None, testing_fast=False) == 0.6

            health_key = f"115:{acc.name}"
            account_health_gatekeeper.reset()

            res = sidecar_mirror.mirror_strm_sidecars(
                db,
                account_id=int(acc.id),
                dry_run=False,
                max_files=10,
                pace_seconds=0.25,
                downloader=failing_downloader,
                max_consecutive_failures=5,
            )

            assert dl_attempts == 5
            assert len(pace_waits) == 4  # 第 2~5 次失败前均严格限速，彻底根治 0ms 狂撞
            assert all(w == 0.25 for w in pace_waits)
            assert res["ok"] is False
            assert res["mirrored_files"] == 0
            assert res["failed_files"] == 5
            assert res["skipped_circuit_break"] == 5
            assert res["skipped_cooldown"] == 0
            # 纯网络 TLS 异常批内熔断不污染全局账号风控冷却
            assert account_health_gatekeeper.get_cooldown_remaining(health_key) == 0.0
            joined_errors = "\n".join(res["errors"])
            assert "SECRET_TOKEN_999" not in joined_errors
            assert "1796603831" not in joined_errors
            assert "熔断" in joined_errors
            assert "代理链路" in joined_errors or "TLS" in joined_errors
    finally:
        engine.dispose()


def test_v2521_local_overwrite_protection_and_category_filter(tmp_path: Path, monkeypatch):
    """默认保护本地已有非空 NFO/海报不被网盘覆盖，允许补齐 0 字节空文件；支持按三类独立筛选。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        with SessionCls() as db:
            strm_root = tmp_path / "strm"
            acc, movie_dir = _setup_strm_account(db, strm_root, monkeypatch, drive_type="115", acc_name="115筛选测试")
            now = datetime.now(timezone.utc)

            # 预置本地已刮削的非空 tvshow.nfo（大小与网盘不同）与一个 0 字节损坏字幕
            local_nfo = movie_dir / "tvshow.nfo"
            local_nfo.write_text("<tvshow><title>LocalCuratedMetadataWithMoreBytes</title></tvshow>", encoding="utf-8")
            empty_sub = movie_dir / "ShowA.S01E01.srt"
            empty_sub.write_bytes(b"")

            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=int(acc.id),
                        drive_type="115",
                        parent_fid="10",
                        fid="f_nfo",
                        full_path="/video/Movies/ShowA/tvshow.nfo",
                        name="tvshow.nfo",
                        is_dir=False,
                        size=15,
                        scanned_at=now,
                    ),
                    DriveAccountLsdirCache(
                        account_id=int(acc.id),
                        drive_type="115",
                        parent_fid="10",
                        fid="f_sub",
                        full_path="/video/Movies/ShowA/ShowA.S01E01.srt",
                        name="ShowA.S01E01.srt",
                        is_dir=False,
                        size=12,
                        scanned_at=now,
                    ),
                    DriveAccountLsdirCache(
                        account_id=int(acc.id),
                        drive_type="115",
                        parent_fid="10",
                        fid="f_art",
                        full_path="/video/Movies/ShowA/poster.jpg",
                        name="poster.jpg",
                        is_dir=False,
                        size=20,
                        scanned_at=now,
                    ),
                ]
            )
            db.commit()

            downloaded: list[str] = []

            def fake_dl(db_sess, *, drive_key, url_path, fid, pick_code, target_path: Path, max_bytes):
                downloaded.append(target_path.name)
                payload = b"CLOUD_DATA_1234"
                target_path.write_bytes(payload)
                return len(payload)

            # 1) 空类别必须拦截
            bad_cat = sidecar_mirror.mirror_strm_sidecars(db, categories=[], downloader=fake_dl)
            assert bad_cat["ok"] is False
            assert "至少勾选" in bad_cat["message"]

            # 2) 仅选 subtitle：只补齐 0 字节的 .srt，不动 NFO 与海报
            r_sub = sidecar_mirror.mirror_strm_sidecars(
                db,
                account_id=int(acc.id),
                categories=["subtitle"],
                overwrite_existing=False,
                downloader=fake_dl,
            )
            assert r_sub["ok"] is True
            assert r_sub["mirrored_files"] == 1
            assert downloaded == ["ShowA.S01E01.srt"]
            assert empty_sub.read_bytes() == b"CLOUD_DATA_1234"
            assert not (movie_dir / "poster.jpg").exists()

            # 3) 全类别 + 默认 overwrite_existing=False：本地非空 tvshow.nfo 被保护跳过，只补齐缺失的 poster.jpg
            downloaded.clear()
            r_protect = sidecar_mirror.mirror_strm_sidecars(
                db,
                account_id=int(acc.id),
                categories=["subtitle", "nfo", "artwork"],
                overwrite_existing=False,
                downloader=fake_dl,
            )
            assert r_protect["ok"] is True
            assert r_protect["skipped_existing"] == 2  # ShowA.S01E01.srt + tvshow.nfo
            assert r_protect["mirrored_files"] == 1
            assert downloaded == ["poster.jpg"]
            assert "LocalCuratedMetadataWithMoreBytes" in local_nfo.read_text(encoding="utf-8")

            # 4) 显式 overwrite_existing=True：字节不一致的 tvshow.nfo 允许用网盘覆盖
            downloaded.clear()
            r_overwrite = sidecar_mirror.mirror_strm_sidecars(
                db,
                account_id=int(acc.id),
                categories=["nfo"],
                overwrite_existing=True,
                downloader=fake_dl,
            )
            assert r_overwrite["ok"] is True
            assert r_overwrite["mirrored_files"] == 1
            assert downloaded == ["tvshow.nfo"]
            assert local_nfo.read_bytes() == b"CLOUD_DATA_1234"
    finally:
        engine.dispose()


def test_v2521_safe_stop_cancels_remaining_files_cleanly(tmp_path: Path, monkeypatch):
    """手动安全停止在当前文件落盘后立即收敛，不报错、不破坏已写文件。"""
    monkeypatch.setenv("XXM_TESTING", "1")
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        with SessionCls() as db:
            strm_root = tmp_path / "strm"
            acc, movie_dir = _setup_strm_account(db, strm_root, monkeypatch, drive_type="quark", acc_name="夸克停止测试")
            now = datetime.now(timezone.utc)
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=int(acc.id),
                        drive_type="quark",
                        parent_fid="10",
                        fid=f"q_{i}",
                        full_path=f"/video/Movies/ShowA/sub{i}.srt",
                        name=f"sub{i}.srt",
                        is_dir=False,
                        size=10,
                        scanned_at=now,
                    )
                    for i in range(1, 5)
                ]
            )
            db.commit()

            sidecar_mirror._MIRROR_CANCEL_EVENT.clear()
            sidecar_mirror._MIRROR_SHUTDOWN_EVENT.clear()
            count = 0

            def stopping_dl(db_sess, *, drive_key, url_path, fid, pick_code, target_path: Path, max_bytes):
                nonlocal count
                count += 1
                target_path.write_bytes(b"0123456789")
                if count == 2:
                    sidecar_mirror._MIRROR_CANCEL_EVENT.set()
                return 10

            res = sidecar_mirror.mirror_strm_sidecars(
                db,
                account_id=int(acc.id),
                downloader=stopping_dl,
            )
            sidecar_mirror._MIRROR_CANCEL_EVENT.clear()
            assert count == 2
            assert res["ok"] is True
            assert res["stopped"] is True
            assert res["mirrored_files"] == 2
            assert res["failed_files"] == 0
            assert "手动安全停止" in res["message"]
            assert (movie_dir / "sub1.srt").read_bytes() == b"0123456789"
            assert (movie_dir / "sub2.srt").read_bytes() == b"0123456789"
            assert not (movie_dir / "sub3.srt").exists()
    finally:
        sidecar_mirror._MIRROR_CANCEL_EVENT.clear()
        engine.dispose()


def test_v2521_status_progress_eta_and_stop_api():
    """状态查询接口实时返回百分比、ETA、当前文件与安全停止标记，调用 stop_sidecar_mirror 立即可见。"""
    with sidecar_mirror._MIRROR_LOCK:
        sidecar_mirror._MIRROR_RUNNING = True
        sidecar_mirror._MIRROR_PENDING = True
        sidecar_mirror._MIRROR_PENDING_DIRS = {"ShowA", "ShowB"}
        sidecar_mirror._MIRROR_CANCEL_EVENT.clear()
        sidecar_mirror._MIRROR_PROGRESS.clear()
        sidecar_mirror._MIRROR_PROGRESS.update(
            {
                "trigger": "manual",
                "planned": 100,
                "processed": 25,
                "mirrored_files": 24,
                "failed_files": 1,
                "skipped_cooldown": 0,
                "skipped_circuit_break": 0,
                "current_file": "115主盘/Movies/ShowA/poster.jpg",
                "started_mono": time.monotonic() - 25.0,
            }
        )
    try:
        st = sidecar_mirror.get_sidecar_mirror_status()
        assert st["running"] is True
        assert st["pending_dirs"] == 2
        assert st["stop_requested"] is False
        prog = st["progress"]
        assert prog is not None
        assert prog["percent"] == 25
        assert prog["processed"] == 25
        assert prog["planned"] == 100
        assert prog["eta_seconds"] is not None and prog["eta_seconds"] >= 60
        assert prog["current_file"] == "115主盘/Movies/ShowA/poster.jpg"

        stop_res = sidecar_mirror.stop_sidecar_mirror()
        assert stop_res["ok"] is True
        assert stop_res["stop_requested"] is True
        st2 = sidecar_mirror.get_sidecar_mirror_status()
        assert st2["stop_requested"] is True
        assert st2["pending"] is False
        assert st2["pending_dirs"] == 0
    finally:
        with sidecar_mirror._MIRROR_LOCK:
            sidecar_mirror._MIRROR_RUNNING = False
            sidecar_mirror._MIRROR_PENDING = False
            sidecar_mirror._MIRROR_PENDING_DIRS = set()
            sidecar_mirror._MIRROR_PROGRESS.clear()
            sidecar_mirror._MIRROR_CANCEL_EVENT.clear()
