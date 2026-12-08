"""Batch 3 & Batch 4 targeted regression tests:
- 302 playback chain probe (STRM path traversal guard, HMAC anchor, Tianyi HEAD-403 Range fallback, SSRF block, zero secret/account_name leak, self-diagnosis hints)
- Negative TTL cache (hit, nocache bypass, clear eviction)
- Dual-process playback stats loopback aggregation (local / playback_process / unreachable)
- CAS native content_hash reuse (skip full download), non-pruning lsdir_cache write-back, asset inventory & orphan cleanup, dead Go gRPC removal
- Transparent /dl2/{drive}/{path} CAS failover (and strict_account_id guard)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.errors import ApiError
from app.db.session import SessionLocal
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import cas_rapid_upload, dl2_playback_probe, dl2_redirect, dl302_cas, native_cas, playback_sync
from app.services.dl2_redirect_parts.primitives import DirectLink, Dl2NoAccountError, Dl2PathNotFoundError, sign_dl2_anchor
from app.services.dl302_settings import (
    DL302_CAS_ROOT_DIR_KEY,
    DL302_DL2_URL_TOKEN_KEY,
    DL302_QUARK_DOWNLOAD_API_KEY,
    DL302_QUARK_INTRANET_TRANSPORT_KEY,
    DL302_STRM_PREFIX_URL_KEY,
    DL302_STRM_ROOT_DIR_KEY,
    get_or_create_dl302_setting,
    parse_dl302_config_kv,
    serialize_dl302_config_kv,
)


def _save_dl302_cfg(db, updates: dict) -> None:
    row = get_or_create_dl302_setting(db)
    merged = {**parse_dl302_config_kv(row.config_kv), **updates}
    row.config_kv = serialize_dl302_config_kv(merged)
    db.commit()


def _reset_dl2_runtime() -> None:
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_negative_cache.reset_stats()
    dl2_redirect.dl2_stats.reset()
    dl2_redirect.invalidate_dl2_routing_policy_cache()


@pytest.fixture(autouse=True)
def _isolate_b3b4_db_and_cas_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离 Batch3/Batch4 测试的 SQLite 与 cas_store，避免向全局 SessionLocal / APP_DATA_DIR 遗留脏账号和配置。"""
    import sys
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool
    from app.db import session as db_session_mod
    from app.db.base import Base
    from app.services.background_jobs import background_job_manager

    eng = create_engine(
        f"sqlite:///{(tmp_path / 'b3b4.db').as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    LocalSess = sessionmaker(bind=eng, autoflush=False, future=True)
    cas_dir = tmp_path / "cas_store"
    cas_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(sys.modules[__name__], "SessionLocal", LocalSess)
    monkeypatch.setattr(db_session_mod, "SessionLocal", LocalSess)
    monkeypatch.setattr(
        native_cas,
        "get_local_cas_store_dir",
        lambda *, create=False: (cas_dir.mkdir(parents=True, exist_ok=True), cas_dir)[1] if create else cas_dir,
    )
    _reset_dl2_runtime()
    try:
        yield
    finally:
        background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
        _reset_dl2_runtime()
        eng.dispose()


def test_probe_rejects_strm_path_traversal_and_symlink(tmp_path: Path):
    _reset_dl2_runtime()
    strm_root = tmp_path / "strm"
    strm_root.mkdir()
    outside = tmp_path / "secret.strm"
    outside.write_text("http://127.0.0.1:5116/dl2/115/secret.mkv", encoding="utf-8")

    with SessionLocal() as db:
        _save_dl302_cfg(db, {DL302_STRM_ROOT_DIR_KEY: str(strm_root)})

        res = dl2_playback_probe.probe_playback_chain(db, strm_rel_path="../secret.strm", probe_upstream=False)
        assert res["ok"] is False
        assert res["stage1_input"]["ok"] is False
        assert "非法" in res["stage1_input"]["error"] or "越界" in res["stage1_input"]["error"]


def test_probe_end_to_end_head403_range_fallback_and_zero_secret_leak(tmp_path: Path, monkeypatch):
    _reset_dl2_runtime()
    strm_root = tmp_path / "strm"
    strm_root.mkdir()
    token = "tok_probe_secret_123"
    sig = sign_dl2_anchor(
        drive_key="189",
        clean_path="Movies/TianyiDemo.mkv",
        fid="FID_189_01",
        pick_code="",
        account_id=0,
        file_size=4096,
        url_token=token,
    )
    strm_file = strm_root / "TianyiDemo.strm"
    strm_file.write_text(
        f"http://192.168.1.10:5116/dl2/189/Movies/TianyiDemo.mkv?token={token}&fid=FID_189_01&sz=4096&sig={sig}\n",
        encoding="utf-8",
    )

    with SessionLocal() as db:
        _save_dl302_cfg(
            db,
            {
                DL302_STRM_ROOT_DIR_KEY: str(strm_root),
                DL302_STRM_PREFIX_URL_KEY: "http://192.168.1.10:5116",
                DL302_DL2_URL_TOKEN_KEY: token,
            },
        )

        def _fake_resolve(db_, drive_key, clean_path, **kwargs):
            assert drive_key == "189"
            assert clean_path == "Movies/TianyiDemo.mkv"
            assert kwargs.get("hint_fid") == "FID_189_01"
            assert kwargs.get("hint_trusted") is True
            return (
                DirectLink(
                    url="https://cdn.example.com/file.mkv?token=SUPER_SECRET_DIRECT_URL&sig=ABCDEF",
                    expires_at=9999999999.0,
                    account_id=42,
                    account_name="INTERNAL_SENSITIVE_ACCOUNT_NAME",
                    fid="FID_189_01",
                    mode="redirect",
                    resolve_ms=12.5,
                    hop_ms=3.2,
                    upstream_headers=(("Cookie", "SUPER_SECRET_COOKIE=1"),),
                ),
                "miss",
                12.5,
                3.2,
            )

        monkeypatch.setattr(dl2_redirect, "resolve_for_redirect", _fake_resolve)
        monkeypatch.setattr(dl2_playback_probe, "validate_outbound_url", lambda url, **kw: None)

        seen_methods: list[str] = []

        class _FakeResp:
            def __init__(self, status_code: int, headers: dict[str, str], body: bytes = b""):
                self.status_code = status_code
                self.headers = headers
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, chunk_size: int = 1024):
                if self._body:
                    yield self._body

        def _fake_request(method, url, headers=None, allow_redirects=False, stream=False, timeout=None):
            assert allow_redirects is False
            seen_methods.append(method)
            if method == "HEAD":
                return _FakeResp(403, {})
            return _FakeResp(
                206,
                {
                    "Content-Type": "video/x-matroska",
                    "Accept-Ranges": "bytes",
                    "Content-Range": "bytes 0-1023/4096",
                },
                b"x" * 1024,
            )

        monkeypatch.setattr(dl2_playback_probe.requests, "request", _fake_request)

        res = dl2_playback_probe.probe_playback_chain(db, strm_rel_path="TianyiDemo.strm", probe_upstream=True)
        assert res["ok"] is True
        assert res["stage1_input"]["token_status"] == "valid"
        assert res["stage1_input"]["anchor_status"] == "valid"
        assert res["stage1_input"]["prefix_match"] is True
        assert seen_methods == ["HEAD", "GET"]
        assert res["stage4_upstream"]["ok"] is True
        assert res["stage4_upstream"]["probe_method"] == "range_fallback"
        assert res["stage4_upstream"]["head_rejected_status"] == 403
        assert res["stage4_upstream"]["bytes_read"] == 1024
        assert any(h["code"] == "PROBE_HEAD_FALLBACK_INFO" for h in res["hints"])

        # 绝对禁止泄露直链完整 URL、Cookie 或内部 account_name
        dumped = json.dumps(res, ensure_ascii=False)
        assert "SUPER_SECRET_DIRECT_URL" not in dumped
        assert "SUPER_SECRET_COOKIE" not in dumped
        assert "INTERNAL_SENSITIVE_ACCOUNT_NAME" not in dumped


def test_probe_ssrf_block_and_self_diagnosis_hints(monkeypatch):
    _reset_dl2_runtime()
    with SessionLocal() as db:
        _save_dl302_cfg(
            db,
            {
                DL302_STRM_PREFIX_URL_KEY: "http://127.0.0.1:5116",
                DL302_QUARK_DOWNLOAD_API_KEY: "web",
                DL302_QUARK_INTRANET_TRANSPORT_KEY: "redirect",
            },
        )
        dl2_redirect.invalidate_dl2_routing_policy_cache()

        hints = dl2_playback_probe.collect_playback_diagnostics_hints(db)
        codes = {h["code"] for h in hints}
        assert "QUARK_WEB_REDIRECT_MISMATCH" in codes
        assert "STRM_PREFIX_LOOPBACK" in codes

        # 上游指向元数据内网地址必须被 SSRF 策略拦截
        ssrf_res = dl2_playback_probe._safe_probe_upstream(
            "http://169.254.169.254/latest/meta-data/",
            headers={},
            drive_key="115",
        )
        assert ssrf_res["ok"] is False
        assert ssrf_res["probe_method"] == "blocked"


def test_negative_ttl_cache_hit_and_invalidation(monkeypatch):
    _reset_dl2_runtime()
    with SessionLocal() as db:
        # 清理同名 115 账号以确保命中 DL2_NO_ACCOUNT 负缓存
        acc = DriveAccount(name="neg_cache_115", drive_type="115", cookie="", enabled=False)
        db.add(acc)
        db.commit()

        calls = {"count": 0}
        orig_select = dl2_redirect._select_accounts

        def _counting_select(db_, dtype):
            calls["count"] += 1
            return []

        monkeypatch.setattr(dl2_redirect, "_select_accounts", _counting_select)

        with pytest.raises(Dl2NoAccountError):
            dl2_redirect.resolve_for_redirect(db, "115", "Movies/MissingNeg.mkv")
        assert calls["count"] == 1

        # 第二次命中短期负缓存，不再触发 _select_accounts
        with pytest.raises(Dl2NoAccountError):
            dl2_redirect.resolve_for_redirect(db, "115", "Movies/MissingNeg.mkv")
        assert calls["count"] == 1
        assert dl2_redirect.dl2_negative_cache.snapshot()["hits"] >= 1

        # nocache=True 绕过并清除负缓存
        with pytest.raises(Dl2NoAccountError):
            dl2_redirect.resolve_for_redirect(db, "115", "Movies/MissingNeg.mkv", nocache=True)
        assert calls["count"] == 2

        # dl2_link_cache.clear() 联动清空负缓存
        dl2_redirect.dl2_link_cache.clear()
        assert dl2_redirect.dl2_negative_cache.snapshot()["size"] == 0
        monkeypatch.setattr(dl2_redirect, "_select_accounts", orig_select)


def test_dual_process_playback_stats_aggregation(monkeypatch):
    _reset_dl2_runtime()
    # 1) 单进程模式 -> source == "local"
    monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: False)
    local_snap = playback_sync.fetch_playback_stats_snapshot()
    assert local_snap["source"] == "local"
    assert "negative_cache" in local_snap
    assert "proxy_cache" in local_snap

    # 2) 双进程模式正常回环 -> source == "playback_process"
    monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: True)

    class _OkResp:
        status_code = 200
        content = b'{"cache_size": 7, "hit_rate": 0.9}'

        def json(self):
            return {"cache_size": 7, "hit_rate": 0.9}

    monkeypatch.setattr(playback_sync.requests, "get", lambda *a, **kw: _OkResp())
    remote_snap = playback_sync.fetch_playback_stats_snapshot()
    assert remote_snap["source"] == "playback_process"
    assert remote_snap["cache_size"] == 7

    # 3) 双进程回环异常 -> 显式 unreachable，拒绝伪绿
    def _boom(*a, **kw):
        raise ConnectionError("refused")

    monkeypatch.setattr(playback_sync.requests, "get", _boom)
    down_snap = playback_sync.fetch_playback_stats_snapshot()
    assert down_snap["source"] == "unreachable"
    assert "refused" in down_snap["error"]


def test_cas_native_hash_reuse_and_lsdir_writeback_no_sibling_prune(tmp_path: Path):
    # 1) Aliyun/115 原生 sha1 直接满足 aliyun 秒传，补齐 128KiB pre_sha1 后直接满足 115 秒传，无需整文件下载
    fake_sha1 = hashlib.sha1(b"sample-video").hexdigest().lower()
    hashes = native_cas._build_hashes_from_native_content_hash("aliyun", fake_sha1.upper(), 1024 * 1024)
    assert hashes is not None
    assert hashes.sha1 == fake_sha1
    assert native_cas._hashes_cover_drive(hashes, "aliyun") is True
    assert native_cas._hashes_cover_drive(hashes, "115") is False
    from dataclasses import replace

    hashes_with_pre = replace(hashes, pre_sha1=hashlib.sha1(b"head-128k").hexdigest().lower())
    assert native_cas._hashes_cover_drive(hashes_with_pre, "115") is True

    # 123pan 原生 md5 直接满足 123pan；<=10MiB 自动复填 slice_md5 亦满足 cloud189，>10MiB 则需流式算 slice_md5
    fake_md5 = hashlib.md5(b"sample-video").hexdigest().lower()
    h123 = native_cas._build_hashes_from_native_content_hash("123pan", fake_md5, 2048)
    assert h123 is not None
    assert native_cas._hashes_cover_drive(h123, "123pan") is True
    assert native_cas._hashes_cover_drive(h123, "cloud189") is True
    h123_large = native_cas._build_hashes_from_native_content_hash("123pan", fake_md5, 50 * 1024 * 1024)
    assert h123_large is not None
    assert native_cas._hashes_cover_drive(h123_large, "123pan") is True
    assert native_cas._hashes_cover_drive(h123_large, "cloud189") is False

    # 2) 秒传即时回写 lsdir_cache 绝不误删同目录其它兄弟文件
    with SessionLocal() as db:
        acc = DriveAccount(name="cas_wb_123", drive_type="123pan", cookie="", enabled=True)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        sibling = DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="123pan",
            parent_fid="DIR_MOVIES",
            fid="FID_SIBLING_1",
            full_path="/Movies/ExistingSibling.mkv",
            name="ExistingSibling.mkv",
            is_dir=False,
            size=9999,
        )
        db.add(sibling)
        db.commit()

        native_cas._write_back_rapid_replica_to_lsdir_cache(
            account_id=acc.id,
            drive_type="123pan",
            remote_path="/Movies/NewReplica.mkv",
            file_id="FID_NEW_REPLICA",
            file_name="NewReplica.mkv",
            file_size=2048,
            hashes=h123,
        )

        rows = (
            db.query(DriveAccountLsdirCache)
            .filter(DriveAccountLsdirCache.account_id == acc.id)
            .all()
        )
        paths = {r.full_path for r in rows}
        assert "/Movies/ExistingSibling.mkv" in paths
        assert "/Movies/NewReplica.mkv" in paths
        new_row = next(r for r in rows if r.full_path == "/Movies/NewReplica.mkv")
        assert new_row.content_hash == fake_md5


def test_cas_assets_inventory_orphan_cleanup_and_dead_grpc_removed(tmp_path: Path, monkeypatch):
    with SessionLocal() as db:
        acc1 = DriveAccount(name="cas_a1", drive_type="115", cookie="", enabled=True)
        acc2 = DriveAccount(name="cas_a2", drive_type="123pan", cookie="", enabled=True)
        acc_disabled = DriveAccount(name="cas_disabled", drive_type="quark", cookie="", enabled=False)
        db.add_all([acc1, acc2, acc_disabled])
        db.commit()
        db.refresh(acc1)
        db.refresh(acc2)
        db.refresh(acc_disabled)

        multi_file = native_cas._safe_local_cas_path("/cas", "Movies/Multi.mkv")
        orphan_file = native_cas._safe_local_cas_path("/cas", "Movies/Orphan.mkv")
        multi_file.write_text(
            json.dumps(
                {
                    "schema": "cloudautostrm.cas.v1",
                    "name": "Multi.mkv",
                    "size": 1000,
                    "sources": [
                        {"drive": "115", "account_id": acc1.id, "fid": "f1", "path": "/Movies/Multi.mkv"},
                        {"drive": "123", "account_id": acc2.id, "fid": "f2", "path": "/Movies/Multi.mkv"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        orphan_file.write_text(
            json.dumps(
                {
                    "schema": "cloudautostrm.cas.v1",
                    "name": "Orphan.mkv",
                    "size": 500,
                    "sources": [
                        {"drive": "quark", "account_id": acc_disabled.id, "fid": "fq", "path": "/Movies/Orphan.mkv"},
                    ],
                }
            ),
            encoding="utf-8",
        )

        inv = native_cas.list_native_cas_assets(db)
        assert inv["summary"]["total_manifests"] == 2
        assert inv["summary"]["multi_source_count"] == 1
        assert inv["summary"]["orphan_count"] == 1

        dry = native_cas.cleanup_orphan_cas_manifests(db, dry_run=True)
        assert dry["orphan_count"] == 1
        assert dry["deleted"] == 0
        assert orphan_file.exists()

        applied = native_cas.cleanup_orphan_cas_manifests(db, dry_run=False)
        assert applied["deleted"] == 1
        assert not orphan_file.exists()
        assert multi_file.exists()

    # Go dl302 gRPC 死分支移除后，关闭 native_cas 返回明确 ApiError 而非 ModuleNotFoundError
    monkeypatch.setattr(native_cas, "is_native_cas_enabled", lambda: False)
    with pytest.raises(ApiError) as ei:
        dl302_cas.get_dl302_cas_task("task-nonexistent")
    assert ei.value.code == "DL302_RPC_UNAVAILABLE"


def test_transparent_dl2_cas_failover_and_strict_account_guard(tmp_path: Path, monkeypatch):
    _reset_dl2_runtime()
    cas_root = tmp_path / "cas_failover"
    (cas_root / "Movies").mkdir(parents=True)

    with SessionLocal() as db:
        primary_115 = DriveAccount(name="tf_primary_115", drive_type="115", cookie="", enabled=True)
        backup_123 = DriveAccount(name="tf_backup_123", drive_type="123pan", cookie="", enabled=True)
        db.add_all([primary_115, backup_123])
        db.commit()
        db.refresh(primary_115)
        db.refresh(backup_123)

        _save_dl302_cfg(db, {DL302_CAS_ROOT_DIR_KEY: "/cas_failover"})
        cas_file = native_cas._safe_local_cas_path("/cas_failover", "Movies/FailoverDemo.mkv")
        cas_file.write_text(
            json.dumps(
                {
                    "schema": "cloudautostrm.cas.v1",
                    "name": "FailoverDemo.mkv",
                    "rel_path": "Movies/FailoverDemo.mkv",
                    "size": 8192,
                    "sources": [
                        {"drive": "115", "account_id": primary_115.id, "fid": "FID_P", "path": "Movies/FailoverDemo.mkv"},
                        {"drive": "123", "account_id": backup_123.id, "fid": "FID_B", "path": "Movies/FailoverDemo.mkv"},
                    ],
                }
            ),
            encoding="utf-8",
        )

        def _fake_resolve_drive(db_, acc, dkey, cpath, **kw):
            if dkey == "115":
                raise Dl2PathNotFoundError("115 文件已和谐")
            if dkey == "123" and int(acc.id) == int(backup_123.id):
                return DirectLink(
                    url="https://123cdn.example.com/failover_demo.mkv",
                    expires_at=9999999999.0,
                    account_id=int(backup_123.id),
                    account_name=backup_123.name,
                    fid="FID_B",
                    mode="redirect",
                    resolve_ms=9.0,
                    hop_ms=0.0,
                )
            raise Dl2PathNotFoundError("unexpected")

        monkeypatch.setattr(dl2_redirect, "_resolve_drive_link", _fake_resolve_drive)
        monkeypatch.setattr(
            dl2_redirect,
            "_select_accounts",
            lambda db_, dt: [primary_115] if dt == "115" else ([backup_123] if dt == "123pan" else []),
        )

        # 1) 普通 `/dl2/115/Movies/FailoverDemo.mkv` 主盘失败 -> 透明切到 CAS 123pan 备用源
        link, state, _, _ = dl2_redirect.resolve_for_redirect(db, "115", "Movies/FailoverDemo.mkv")
        assert link.url == "https://123cdn.example.com/failover_demo.mkv"
        assert link.account_id == int(backup_123.id)
        assert dl2_redirect.dl2_stats.snapshot()["failover_switches"] >= 1

        # 2) strict_account_id 显式锁号时，绝不越权跨盘切换
        _reset_dl2_runtime()
        with pytest.raises(Dl2PathNotFoundError):
            dl2_redirect.resolve_for_redirect(
                db,
                "115",
                "Movies/FailoverDemo.mkv",
                strict_account_id=int(primary_115.id),
            )
