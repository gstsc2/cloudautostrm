"""v2.60.0 CAS 播放链路自愈回归测试（零迁移，隔离 SQLite 库）：

覆盖：
1. 本地旧清单指向已删 139 `_legacy_casx` 文件 -> 首次 404 触发按清单 hashes 自动重新秒传（dedupe=False）
   -> try...finally 精准清 AdapterFactory 缓存 -> 原地原子更新本地清单新 fid（保留未尝试/白名单外 source，不写偏前缀）
   -> 透明返回 302 直链；
2. 并发 single-flight（模拟 HEAD + GET Range 并发撞 404）-> 锁内二次读取本地清单，只秒传 1 次；
3. 非 404 错误（401 / 403 / 429 / 网络超时）绝不触发重新秒传；
4. 全部网盘秒传未命中 -> 60s 有界冷却防播放器重试风暴（且清理/过窗后可恢复）；
5. 本地清单缺失有效 hashes -> 回退 `resolve_or_convert_legacy_cas_from_cloud(..., force_refresh=True)` 无死锁自愈。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.settings import settings
from app.db.base import Base
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.models.drive_account import DriveAccount
from app.services import cas_rapid_upload, dl2_redirect, dl302_settings, native_cas
from app.services.dl2_redirect_parts.pool_cache import dl2_account_snapshot, dl2_path_meta_cache
from app.services.dl2_redirect_parts.primitives import (
    DirectLink,
    Dl2PathNotFoundError,
    Dl2UpstreamError,
    dl2_link_cache,
    dl2_negative_cache,
)


def _make_isolated_db(tmp_path: Path, name: str):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        future=True,
        poolclass=NullPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    return engine, SessionCls


def _reset_dl2_caches() -> None:
    dl2_link_cache.clear()
    dl2_negative_cache.clear()
    dl2_account_snapshot.invalidate()
    dl2_path_meta_cache.clear()
    native_cas.clear_rematerialize_cooldown()


def _write_local_cas(cas_dir: Path, rel_with_prefix: str, payload: dict[str, Any]) -> Path:
    target = cas_dir / rel_with_prefix
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def test_cas_404_triggers_rematerialize_updates_exact_manifest_and_returns_302(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地旧清单（含大写 CAS/ 前缀）指向已删 139 _legacy_casx 文件 -> 404 自动重新秒传 -> 原地更新清单 -> 透明 302。"""
    from app.api.routes import dl2 as dl2_route
    from app.main import app
    from app.services.dl2_redirect_parts import router as dl2_router_mod

    _reset_dl2_caches()
    data_dir = tmp_path / "appdata"
    cas_store = data_dir / "cas_store"
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))

    engine, SessionCls = _make_isolated_db(tmp_path, "cas_heal_302.db")
    with SessionCls() as db:
        dl302_settings.update_dl302_setting(db, payload={"dl2_url_token": "", "cas_root_dir": "/cas"})
        acc139 = DriveAccount(
            name="139-main",
            drive_type="cloud139",
            cookie="authorization=Basic fake",
            config_json=json.dumps({"authorization": "Basic fake"}, ensure_ascii=False),
            enabled=True,
            priority=10,
        )
        acc115 = DriveAccount(
            name="115-bak",
            drive_type="115",
            cookie="UID=1_A_1;CID=c1;SEID=s1",
            config_json=json.dumps({"cookie": "UID=1_A_1;CID=c1;SEID=s1"}, ensure_ascii=False),
            enabled=True,
            priority=20,
        )
        db.add_all([acc139, acc115])
        db.commit()
        acc139_id = int(acc139.id)
        acc115_id = int(acc115.id)

    # 故意落盘在大写 CAS/ 目录下，验证原地原子覆写命中路径而非另写到 cas/ 下
    sha256_hex = "a" * 64
    old_manifest = {
        "schema_version": 1,
        "engine": "cloudautostrm-native-cas",
        "name": "Demo.mp4",
        "rel_path": "Movies/Demo.mp4",
        "size": 104857600,
        "hashes": {
            "md5": "",
            "sha1": "",
            "sha256": sha256_hex,
            "pre_sha1": "",
            "pre_md5": "",
            "slice_md5": "",
        },
        "sources": [
            {
                "drive": "139",
                "drive_type": "cloud139",
                "account_id": acc139_id,
                "account_name": "139-main",
                "fid": "old-deleted-fid-139",
                "path": "/cas/_legacy_casx/Movies/Demo.mp4",
                "rapid_uploaded": True,
                "legacy_casx_converted": True,
            },
            # 另一条被 allowlist 排除/未尝试的备用源（用于验证剔除失效 source 时保留其他 source）
            {
                "drive": "115",
                "drive_type": "115",
                "account_id": acc115_id,
                "account_name": "115-bak",
                "fid": "untouched-115-fid",
                "path": "/Media/Movies/Demo.mp4",
                "role": "origin",
            },
        ],
    }
    manifest_file = _write_local_cas(cas_store, "CAS/Movies/Demo.mp4.cas", old_manifest)

    # 路由真实引擎切至隔离库，且不 override get_db
    monkeypatch.setattr(dl2_route, "db_engine", engine)
    monkeypatch.setattr("app.db.session.engine", engine)
    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)
    dl2_router_mod.invalidate_dl2_routing_policy_cache()
    monkeypatch.setattr(dl2_route, "schedule_next_episode_prewarm", lambda **_kw: None)

    class _Fake139Adapter:
        is_active = True

        def get_download_url_by_fid(self, fid: str, user_agent: str = "", **_kw: Any) -> str:
            if fid == "old-deleted-fid-139":
                raise RuntimeError("中国移动云盘文件不存在")
            if fid == "new-healed-fid-139":
                return "https://cdn139.example.com/healed/Demo.mp4"
            raise RuntimeError(f"unexpected fid={fid}")

        def resolve_download_by_path(self, path: str, user_agent: str = "") -> dict[str, Any]:
            raise RuntimeError("中国移动云盘路径不存在")

    fake_139 = _Fake139Adapter()
    monkeypatch.setattr(dl2_redirect, "_get_or_init_adapter", lambda *_a, **_kw: fake_139)
    monkeypatch.setattr(AdapterFactory, "create_adapter", classmethod(lambda cls, *_a, **_kw: fake_139))

    cleared_calls: list[tuple[str | None, str | None]] = []
    real_clear_cache = AdapterFactory.clear_cache

    def _spy_clear_cache(*, drive_type: str | None = None, account_name: str | None = None) -> int:
        cleared_calls.append((drive_type, account_name))
        return real_clear_cache(drive_type=drive_type, account_name=account_name)

    monkeypatch.setattr(AdapterFactory, "clear_cache", _spy_clear_cache)

    rapid_calls: list[dict[str, Any]] = []

    def _fake_rapid_upload(adapter, drive_type, *, parent_path, file_name, hashes, dedupe=True, **_kw):
        rapid_calls.append(
            {
                "drive_type": drive_type,
                "parent_path": parent_path,
                "file_name": file_name,
                "sha256": hashes.sha256,
                "size": hashes.size,
                "dedupe": dedupe,
            }
        )
        return cas_rapid_upload.RapidUploadResult(
            drive_type="cloud139",
            matched=True,
            file_id="new-healed-fid-139",
            remote_path=f"{parent_path.rstrip('/')}/{file_name}",
        )

    monkeypatch.setattr(cas_rapid_upload, "attempt_rapid_upload", _fake_rapid_upload)

    # 先验证带 allowed_drive_keys={"139"} 时：115 源被排除不尝试，仅 139 404 后自愈并保留 115 源
    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        link, _state, _rms, _hms = dl2_redirect.resolve_for_redirect_in_fresh_session(
            engine,
            "cas",
            "Movies/Demo.mp4.cas",
            user_agent="Infuse/8.0",
            allowed_drive_keys={"139"},
        )
        assert link.url == "https://cdn139.example.com/healed/Demo.mp4"
        assert link.fid == "new-healed-fid-139"
        assert len(rapid_calls) == 1
        assert rapid_calls[0]["drive_type"] == "cloud139"
        assert rapid_calls[0]["parent_path"] == "/cas/_legacy_casx/Movies"
        assert rapid_calls[0]["file_name"] == "Demo.mp4"
        assert rapid_calls[0]["sha256"] == sha256_hex
        assert rapid_calls[0]["size"] == 104857600
        assert rapid_calls[0]["dedupe"] is False
        assert ("cloud139", "139-main") in cleared_calls

        # 断言原地更新了原大写 CAS/ 清单，且未写偏到小写 cas/ 路径（在区分大小写或独立校验其 JSON 内容）
        updated = json.loads(manifest_file.read_text(encoding="utf-8"))
        fids = [s.get("fid") for s in updated["sources"]]
        assert "new-healed-fid-139" in fids
        assert "old-deleted-fid-139" not in fids
        # 未尝试/被白名单排除的 115 源必须完整保留
        assert "untouched-115-fid" in fids

        # 再次通过真实 HTTP GET /dl2/cas/Movies/Demo.mp4.cas（不 override get_db）应直接命中新 fid 返回 302
        _reset_dl2_caches()
        client = TestClient(app, raise_server_exceptions=True)
        resp = client.get(
            "/dl2/cas/Movies/Demo.mp4.cas",
            headers={"User-Agent": "Infuse/8.0"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert resp.headers["location"] == "https://cdn139.example.com/healed/Demo.mp4"
        assert "no-store" in resp.headers.get("cache-control", "").lower()
        # 第二次请求直接走刷新后的 new-healed-fid-139，不再重复秒传
        assert len(rapid_calls) == 1
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)
        engine.dispose()


def test_cas_rematerialize_concurrent_single_flight_only_uploads_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发 HEAD + GET Range 同时撞 404 时，锁内二次读取本地清单，严格只执行 1 次秒传。"""
    _reset_dl2_caches()
    data_dir = tmp_path / "appdata_sf"
    cas_store = data_dir / "cas_store"
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))

    engine, SessionCls = _make_isolated_db(tmp_path, "cas_sf.db")
    with SessionCls() as db:
        acc139 = DriveAccount(
            name="139-sf",
            drive_type="cloud139",
            cookie="authorization=Basic sf",
            config_json=json.dumps({"authorization": "Basic sf"}, ensure_ascii=False),
            enabled=True,
            priority=10,
        )
        db.add(acc139)
        db.commit()
        acc139_id = int(acc139.id)

    old_source = {
        "drive": "139",
        "drive_type": "cloud139",
        "account_id": acc139_id,
        "fid": "stale-fid-sf",
        "path": "/cas/_legacy_casx/Show/Ep01.mp4",
        "legacy_casx_converted": True,
    }
    manifest = {
        "schema_version": 1,
        "name": "Ep01.mp4",
        "rel_path": "Show/Ep01.mp4",
        "size": 52428800,
        "hashes": {"md5": "", "sha1": "", "sha256": "b" * 64, "pre_sha1": "", "pre_md5": "", "slice_md5": ""},
        "sources": [old_source],
    }
    _write_local_cas(cas_store, "cas/Show/Ep01.mp4.cas", manifest)

    monkeypatch.setattr(AdapterFactory, "create_adapter", classmethod(lambda cls, *_a, **_kw: type("_Ad", (), {"is_active": True})()))

    upload_count = 0
    upload_lock = threading.Lock()

    def _slow_rapid_upload(*_a, **_kw):
        nonlocal upload_count
        time.sleep(0.08)
        with upload_lock:
            upload_count += 1
            idx = upload_count
        return cas_rapid_upload.RapidUploadResult(
            drive_type="cloud139",
            matched=True,
            file_id=f"fresh-fid-sf-{idx}",
            remote_path="/cas/_legacy_casx/Show/Ep01.mp4",
        )

    monkeypatch.setattr(cas_rapid_upload, "attempt_rapid_upload", _slow_rapid_upload)

    barrier = threading.Barrier(4)
    results: list[dict[str, Any]] = []
    res_lock = threading.Lock()

    def _worker() -> None:
        barrier.wait()
        with SessionCls() as sdb:
            out = native_cas.rematerialize_cas_manifest_sources(
                sdb,
                "Show/Ep01.mp4.cas",
                manifest,
                cas_root_dir="/cas",
                preferred_drive="139",
                failed_sources=[old_source],
            )
        with res_lock:
            results.append(out)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    try:
        assert len(results) == 4
        assert all(r.get("ok") is True for r in results)
        assert upload_count == 1
        reused_flags = [bool(r.get("reused_from_concurrent")) for r in results]
        assert reused_flags.count(False) == 1
        assert reused_flags.count(True) == 3
        for r in results:
            assert any(s.get("fid") == "fresh-fid-sf-1" for s in (r.get("new_sources") or []))
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "err_msg",
    [
        "HTTP 401 Unauthorized",
        "HTTP 403 Forbidden",
        "HTTP 429 Too Many Requests",
        "ReadTimeout: upstream timed out",
    ],
)
def test_cas_non_404_errors_never_trigger_rematerialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    err_msg: str,
) -> None:
    """401 / 403 / 429 / 网络超时等非缺失错误绝不触发重新秒传。"""
    _reset_dl2_caches()
    data_dir = tmp_path / f"appdata_non404_{abs(hash(err_msg)) % 10000}"
    cas_store = data_dir / "cas_store"
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))

    engine, SessionCls = _make_isolated_db(tmp_path, f"non404_{abs(hash(err_msg)) % 10000}.db")
    with SessionCls() as db:
        acc139 = DriveAccount(
            name="139-err",
            drive_type="cloud139",
            cookie="authorization=Basic x",
            config_json=json.dumps({"authorization": "Basic x"}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc139)
        db.commit()
        acc139_id = int(acc139.id)

    _write_local_cas(
        cas_store,
        "cas/Movies/Err.mp4.cas",
        {
            "schema_version": 1,
            "name": "Err.mp4",
            "rel_path": "Movies/Err.mp4",
            "size": 1024000,
            "hashes": {"sha256": "c" * 64},
            "sources": [
                {"drive": "139", "drive_type": "cloud139", "account_id": acc139_id, "fid": "fid-1", "path": "/cas/Movies/Err.mp4"}
            ],
        },
    )

    monkeypatch.setattr(
        dl2_redirect,
        "_resolve_drive_link",
        lambda *_a, **_kw: (_ for _ in ()).throw(Dl2UpstreamError(err_msg)),
    )
    remat_called = 0

    def _spy_remat(*_a, **_kw):
        nonlocal remat_called
        remat_called += 1
        return {"ok": False, "reason": "should not be called"}

    monkeypatch.setattr(native_cas, "rematerialize_cas_manifest_sources", _spy_remat)

    try:
        with SessionCls() as db:
            with pytest.raises(Dl2UpstreamError) as exc_info:
                dl2_redirect._resolve_cas_manifest_link(db, "cas", "Movies/Err.mp4.cas")
        assert exc_info.value.detail == err_msg
        assert remat_called == 0
    finally:
        engine.dispose()


def test_cas_rematerialize_all_missed_enters_60s_cooldown_and_clears_adapter_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """所有可用网盘秒传均未命中时进入 60s 有界冷却，后续播放器重试短路返回 404 不打爆上游 API。"""
    _reset_dl2_caches()
    data_dir = tmp_path / "appdata_cd"
    cas_store = data_dir / "cas_store"
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))

    engine, SessionCls = _make_isolated_db(tmp_path, "cas_cd.db")
    with SessionCls() as db:
        acc139 = DriveAccount(
            name="139-miss",
            drive_type="cloud139",
            cookie="authorization=Basic miss",
            config_json=json.dumps({"authorization": "Basic miss"}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc139)
        db.commit()
        acc139_id = int(acc139.id)

    _write_local_cas(
        cas_store,
        "cas/Movies/Miss.mp4.cas",
        {
            "schema_version": 1,
            "name": "Miss.mp4",
            "rel_path": "Movies/Miss.mp4",
            "size": 2048000,
            "hashes": {"sha256": "d" * 64},
            "sources": [
                {"drive": "139", "drive_type": "cloud139", "account_id": acc139_id, "fid": "dead-fid", "path": "/cas/Movies/Miss.mp4"}
            ],
        },
    )

    monkeypatch.setattr(
        dl2_redirect,
        "_resolve_drive_link",
        lambda *_a, **_kw: (_ for _ in ()).throw(Dl2PathNotFoundError("139 文件不存在")),
    )
    monkeypatch.setattr(AdapterFactory, "create_adapter", classmethod(lambda cls, *_a, **_kw: type("_Ad", (), {"is_active": True})()))

    cleared: list[tuple[str | None, str | None]] = []
    real_clear = AdapterFactory.clear_cache
    monkeypatch.setattr(
        AdapterFactory,
        "clear_cache",
        lambda *, drive_type=None, account_name=None: (cleared.append((drive_type, account_name)), real_clear(drive_type=drive_type, account_name=account_name))[1],
    )

    rapid_calls = 0

    def _always_miss(*_a, **_kw):
        nonlocal rapid_calls
        rapid_calls += 1
        return cas_rapid_upload.RapidUploadResult(drive_type="cloud139", matched=False, reason="云端无此哈希")

    monkeypatch.setattr(cas_rapid_upload, "attempt_rapid_upload", _always_miss)

    # 控制单调时钟验证 60s 冷却与过期恢复
    fake_now = [100.0]
    monkeypatch.setattr(native_cas.time, "monotonic", lambda: fake_now[0])

    try:
        with SessionCls() as db:
            # 第 1 次：尝试秒传 1 次，失败并写入 60s 冷却
            with pytest.raises(Dl2PathNotFoundError) as exc1:
                dl2_redirect._resolve_cas_manifest_link(db, "cas", "Movies/Miss.mp4.cas")
            assert "云端无此哈希" in exc1.value.message
            assert rapid_calls == 1
            assert ("cloud139", "139-miss") in cleared

            # 第 2、3 次（冷却期内）：短路拒绝，不再触发 attempt_rapid_upload
            fake_now[0] = 120.0
            with pytest.raises(Dl2PathNotFoundError) as exc2:
                dl2_redirect._resolve_cas_manifest_link(db, "cas", "Movies/Miss.mp4.cas")
            assert "冷却中" in exc2.value.message
            with pytest.raises(Dl2PathNotFoundError):
                dl2_redirect._resolve_cas_manifest_link(db, "cas", "Movies/Miss.mp4.cas")
            assert rapid_calls == 1

            # 超过 60s 后冷却自动失效，允许重新尝试
            fake_now[0] = 165.0
            with pytest.raises(Dl2PathNotFoundError):
                dl2_redirect._resolve_cas_manifest_link(db, "cas", "Movies/Miss.mp4.cas")
            assert rapid_calls == 2
    finally:
        engine.dispose()


def test_cas_missing_hashes_falls_back_to_force_refresh_cloud_without_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地清单缺少有效 hashes 时，回退强制重拉云端 .cas（force_refresh=True）且同线程锁可重入不死锁。"""
    _reset_dl2_caches()
    data_dir = tmp_path / "appdata_nohash"
    cas_store = data_dir / "cas_store"
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))

    engine, SessionCls = _make_isolated_db(tmp_path, "cas_nohash.db")
    with SessionCls() as db:
        acc139 = DriveAccount(
            name="139-cloud",
            drive_type="cloud139",
            cookie="authorization=Basic c",
            config_json=json.dumps({"authorization": "Basic c"}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc139)
        db.commit()
        acc139_id = int(acc139.id)

    # 本地旧清单缺少 hashes，仅有失效 source
    _write_local_cas(
        cas_store,
        "cas/Movies/NoHash.mp4.cas",
        {
            "schema_version": 1,
            "name": "NoHash.mp4",
            "rel_path": "Movies/NoHash.mp4",
            "size": 0,
            "hashes": {},
            "sources": [
                {"drive": "139", "drive_type": "cloud139", "account_id": acc139_id, "fid": "gone-fid", "path": "/cas/Movies/NoHash.mp4"}
            ],
        },
    )

    # 模拟云端旧版 CASX 侧车内容（base64 JSON）
    cloud_cas_raw = base64.b64encode(
        json.dumps({"name": "NoHash.mp4", "size": 999999, "sha256": "e" * 64}).encode("utf-8")
    )
    monkeypatch.setattr(
        native_cas,
        "_download_small_cloud_cas_bytes",
        lambda db, clean_path="", preferred_drive="": (cloud_cas_raw, db.get(DriveAccount, acc139_id), "/cas/Movies/NoHash.mp4.cas"),
    )
    monkeypatch.setattr(AdapterFactory, "create_adapter", classmethod(lambda cls, *_a, **_kw: type("_Ad", (), {"is_active": True})()))
    monkeypatch.setattr(
        cas_rapid_upload,
        "attempt_rapid_upload",
        lambda *_a, dedupe=True, **_kw: cas_rapid_upload.RapidUploadResult(
            drive_type="cloud139",
            matched=True,
            file_id="cloud-refreshed-fid",
            remote_path="/cas/_legacy_casx/Movies/NoHash.mp4",
        ),
    )

    def _fake_resolve(db, account, drive_key, clean_path, *, cached_fid=None, **_kw):
        if cached_fid == "gone-fid":
            raise Dl2PathNotFoundError("deleted on cloud")
        assert cached_fid == "cloud-refreshed-fid"
        return DirectLink(
            url="https://cdn139.example.com/cloud-refreshed.mp4",
            fid="cloud-refreshed-fid",
            account_name="139-cloud",
            mode="redirect",
            account_id=acc139_id,
            size=999999,
        )

    monkeypatch.setattr(dl2_redirect, "_resolve_drive_link", _fake_resolve)

    try:
        with SessionCls() as db:
            link = dl2_redirect._resolve_cas_manifest_link(db, "cas", "Movies/NoHash.mp4.cas")
        assert link.url == "https://cdn139.example.com/cloud-refreshed.mp4"
        assert link.fid == "cloud-refreshed-fid"
    finally:
        engine.dispose()


def test_cas_rematerialize_no_db_connection_held_during_rapid_upload_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v2.60.1: 通过 resolve_for_redirect_in_fresh_session 触发 CAS 404 自愈时，并发与秒传网络 I/O 期间零 DB 连接占用。"""
    from sqlalchemy import event

    _reset_dl2_caches()
    data_dir = tmp_path / "appdata_nodb"
    cas_store = data_dir / "cas_store"
    monkeypatch.setattr(settings, "app_data_dir", str(data_dir))

    engine, SessionCls = _make_isolated_db(tmp_path, "cas_nodb_io.db")
    with SessionCls() as db:
        dl302_settings.update_dl302_setting(db, payload={"dl2_url_token": "", "cas_root_dir": "/cas"})
        acc139 = DriveAccount(
            name="139-nodb",
            drive_type="cloud139",
            cookie="authorization=Basic nodb",
            config_json=json.dumps({"authorization": "Basic nodb"}, ensure_ascii=False),
            enabled=True,
            priority=10,
        )
        db.add(acc139)
        db.commit()
        acc139_id = int(acc139.id)

    _write_local_cas(
        cas_store,
        "cas/Movies/NoDbHold.mp4.cas",
        {
            "schema_version": 1,
            "name": "NoDbHold.mp4",
            "rel_path": "Movies/NoDbHold.mp4",
            "size": 8888888,
            "hashes": {"sha256": "f" * 64},
            "sources": [
                {
                    "drive": "139",
                    "drive_type": "cloud139",
                    "account_id": acc139_id,
                    "fid": "gone-nodb-fid",
                    "path": "/cas/_legacy_casx/Movies/NoDbHold.mp4",
                    "legacy_casx_converted": True,
                }
            ],
        },
    )

    checked_out = 0
    co_lock = threading.Lock()
    observed_checked_out_during_io: list[int] = []

    @event.listens_for(engine, "checkout")
    def _on_checkout(*_a: Any) -> None:
        nonlocal checked_out
        with co_lock:
            checked_out += 1

    @event.listens_for(engine, "checkin")
    def _on_checkin(*_a: Any) -> None:
        nonlocal checked_out
        with co_lock:
            checked_out = max(0, checked_out - 1)

    class _Fake139:
        is_active = True

        def get_download_url_by_fid(self, fid: str, user_agent: str = "", **_kw: Any) -> str:
            if fid == "gone-nodb-fid":
                raise RuntimeError("中国移动云盘文件不存在")
            if fid == "healed-nodb-fid":
                return "https://cdn139.example.com/nodb-healed.mp4"
            raise RuntimeError(f"unexpected fid={fid}")

        def resolve_download_by_path(self, path: str, user_agent: str = "") -> dict[str, Any]:
            raise RuntimeError("中国移动云盘路径不存在")

    fake_ad = _Fake139()
    monkeypatch.setattr(dl2_redirect, "_get_or_init_adapter", lambda *_a, **_kw: fake_ad)
    monkeypatch.setattr(AdapterFactory, "create_adapter", classmethod(lambda cls, *_a, **_kw: fake_ad))

    upload_calls = 0
    upload_lock = threading.Lock()

    def _fake_rapid(*_a: Any, **_kw: Any) -> cas_rapid_upload.RapidUploadResult:
        nonlocal upload_calls
        # 在模拟长网络 I/O 期间采样活跃 DB 连接数，必须严格为 0
        with co_lock:
            observed_checked_out_during_io.append(checked_out)
        time.sleep(0.06)
        with co_lock:
            observed_checked_out_during_io.append(checked_out)
        with upload_lock:
            upload_calls += 1
        return cas_rapid_upload.RapidUploadResult(
            drive_type="cloud139",
            matched=True,
            file_id="healed-nodb-fid",
            remote_path="/cas/_legacy_casx/Movies/NoDbHold.mp4",
        )

    monkeypatch.setattr(cas_rapid_upload, "attempt_rapid_upload", _fake_rapid)

    barrier = threading.Barrier(3)
    links: list[DirectLink] = []
    errors: list[Exception] = []
    res_lock = threading.Lock()

    def _worker() -> None:
        try:
            barrier.wait()
            lnk, _st, _rms, _hms = dl2_redirect.resolve_for_redirect_in_fresh_session(
                engine,
                "cas",
                "Movies/NoDbHold.mp4.cas",
                user_agent="Infuse/8.0",
            )
            with res_lock:
                links.append(lnk)
        except Exception as exc:
            with res_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    try:
        assert not errors, errors
        assert len(links) == 3
        assert all(lnk.fid == "healed-nodb-fid" for lnk in links)
        assert upload_calls == 1
        assert observed_checked_out_during_io and all(c == 0 for c in observed_checked_out_during_io), (
            f"DB connection leaked during rapid upload I/O: {observed_checked_out_during_io}"
        )
    finally:
        engine.dispose()
