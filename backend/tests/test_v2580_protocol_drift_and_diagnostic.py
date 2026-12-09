"""v2.58.0 Wave 1 (API-1 / API-2) 与大包薄拆回归测试：
1. DriveErrorKind.PROTOCOL_DRIFT 分类、按 (drive_type, channel) 合并告警与 /api/diagnostics/status 遥测；
2. extract_listing_items_strict 严格区分合法空列表与缺核心键 Fail-Closed；
3. 非空大目录归零断崖保护（Freeze & Alert）与人工 force_empty_overwrite=True 放行；
4. run_strm_sync（经 5 阶段薄拆 sync_stages）遇断崖冻结强制降级 prune_orphans=False 且不删存量 .strm；
5. 白名单 Schema 骨架式「一键脱敏协议诊断快照」（防敏感值/文件名泄露、60s 冷却、漂移自诊断）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.errors import ApiError
from app.db.base import Base
from app.extensions.runtime.drive_op import (
    DriveErrorKind,
    ProtocolDriftError,
    account_health_gatekeeper,
    classify_drive_error,
)
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl302_settings, dl302_strm, drive_account_lsdir_scan as scan_mod
from app.services.drive_account_lsdir_cache import upsert_drive_account_lsdir_items
from app.services.drive_protocol_diagnostic import (
    capture_drive_protocol_diagnostic_snapshot,
    extract_json_schema_skeleton,
    extract_whitelisted_status_fields,
    reset_protocol_diagnostic_cooldowns,
)
from app.services.lsdir_engine.cliff_guard import extract_listing_items_strict


def _make_file_session(tmp_path: Path, name: str = "wave1.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine), engine


def test_protocol_drift_classification_and_channel_dedup():
    account_health_gatekeeper.reset()
    try:
        err = ProtocolDriftError("ls_dir missing list", drive_type="123pan", channel="web")
        cls = classify_drive_error(err, drive_type="123pan")
        assert cls.kind == DriveErrorKind.PROTOCOL_DRIFT
        assert cls.retryable is False

        cls2 = classify_drive_error("ls_dir protocol_drift: missing or non-list 'data.list' payload")
        assert cls2.kind == DriveErrorKind.PROTOCOL_DRIFT

        # 同一 (drive_type, channel) 6 小时窗口内只告警 1 次；不同 channel 独立计数
        assert account_health_gatekeeper.record_protocol_drift(
            "acc:1", drive_type="123pan", channel="web", reason="missing_list"
        ) is True
        assert account_health_gatekeeper.record_protocol_drift(
            "acc:2", drive_type="123pan", channel="web", reason="missing_list"
        ) is False
        assert account_health_gatekeeper.record_protocol_drift(
            "acc:3", drive_type="123pan", channel="openapi", reason="missing_list"
        ) is True

        snap = account_health_gatekeeper.snapshot_protocol_drift()
        assert len(snap) == 2
        web_row = next(r for r in snap if r["drive_type"] == "123pan" and r["channel"] == "web")
        assert web_row["hits"] == 2
        assert web_row["active"] is True
    finally:
        account_health_gatekeeper.reset()


def test_extract_listing_items_strict_fail_closed():
    # 合法空目录与合法条目
    assert extract_listing_items_strict("ls_dir", {"code": 0, "data": {"list": []}}) == []
    assert len(extract_listing_items_strict("ls_dir", {"data": {"list": [{"fid": "1", "file_name": "a.mkv"}]}})) == 1

    # 协议改版 / 缺核心键 / data: null / 非 dict / 条目字段改版一律抛 ProtocolDriftError
    for bad in (
        None,
        "<html>waf</html>",
        {"code": 0},
        {"code": 0, "data": None},
        {"code": 0, "data": {}},
        {"code": 0, "data": {"fileList": []}},
        {"code": 0, "data": {"list": "not-a-list"}},
        {"code": 0, "data": {"list": ["not-a-dict"]}},
        {"code": 0, "data": {"list": [{"fid": "1"}]}},
        {"code": 0, "data": {"list": [{"fileIdV2": "1", "titleV2": "a.mkv"}]}},
        {"code": 1, "protocol_drift": True, "message": "protocol_drift: missing InfoList", "data": {"list": []}},
    ):
        with pytest.raises(ProtocolDriftError):
            extract_listing_items_strict("ls_dir", bad, drive_type="123pan", channel="web")


def test_cliff_drop_guard_freezes_empty_overwrite_and_allows_manual_bypass(tmp_path: Path, monkeypatch):
    Session, engine = _make_file_session(tmp_path, "cliff.db")
    account_health_gatekeeper.reset()
    alerts: list[dict[str, Any]] = []

    state_dir = tmp_path / "scan_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.services.drive_account_lsdir_scan.SessionLocal", Session)
    monkeypatch.setattr("app.services.lsdir_engine.pipeline.SessionLocal", Session)
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_static_state.resolve_drive_account_lsdir_scan_state_dir",
        lambda: str(state_dir),
    )
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_static_state.ensure_drive_account_lsdir_scan_state_dir",
        lambda: str(state_dir),
    )
    monkeypatch.setattr(
        "app.services.notifications.sender.send_runtime_async",
        lambda title, content, **kw: alerts.append({"title": title, "content": content, **kw}) or True,
    )

    try:
        with Session() as db:
            acc = DriveAccount(
                name="pan123_main",
                drive_type="123pan",
                cookie="dummy",
                config_json="{}",
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)

            seed_items = [
                {"fid": f"f{i}", "file_name": f"Movie.{i}.mkv", "size": 1024 * (i + 1), "dir": False}
                for i in range(12)
            ]
            upsert_drive_account_lsdir_items(
                db,
                account_id=acc_id,
                drive_type="123pan",
                parent_fid="dir_movies",
                parent_path="/Movies",
                items=seed_items,
            )
            db.commit()

        class _SuddenEmptyAdapter:
            account_name = "pan123_main"
            config: dict[str, Any] = {}

            def get_fids(self, paths: list[str]):
                return [{"file_path": p, "fid": "dir_movies"} for p in paths]

            def ls_dir(self, fid: str, max_items: int = 0):
                return {"code": 0, "data": {"list": []}}

        # 默认关闭 force_empty_overwrite -> 触发归零断崖保护：不清空缓存、标不完整、发 1 次告警
        stats_frozen = scan_mod._refresh_account_paths(
            account_id=acc_id,
            drive_type="123pan",
            adapter=_SuddenEmptyAdapter(),
            target_paths=[scan_mod.TargetPathSpec(full_path="/Movies", recursive=True)],
            lsdir_scope={"cache_base_path": "/Movies", "lsdir_signature": f"{acc_id}:123pan:/Movies"},
            account_name="pan123_main",
        )
        assert stats_frozen.cliff_frozen_dirs == 1
        assert "/Movies" in stats_frozen.cliff_frozen_paths
        assert stats_frozen.failed_dirs >= 1
        assert scan_mod.scan_is_complete(stats_frozen) is False
        assert len(alerts) == 1
        assert "123pan" in alerts[0]["title"]

        with Session() as db:
            remaining = int(
                db.execute(
                    select(func.count()).select_from(DriveAccountLsdirCache).where(
                        DriveAccountLsdirCache.account_id == acc_id
                    )
                ).scalar()
                or 0
            )
            assert remaining == 12

        # 显式人工放行 force_empty_overwrite=True -> 允许清空原目录缓存
        stats_forced = scan_mod._refresh_account_paths(
            account_id=acc_id,
            drive_type="123pan",
            adapter=_SuddenEmptyAdapter(),
            target_paths=[scan_mod.TargetPathSpec(full_path="/Movies", recursive=True)],
            lsdir_scope={"cache_base_path": "/Movies", "lsdir_signature": f"{acc_id}:123pan:/Movies"},
            account_name="pan123_main",
            force_empty_overwrite=True,
        )
        assert stats_forced.cliff_frozen_dirs == 0
        assert stats_forced.failed_dirs == 0
        with Session() as db:
            remaining_after = int(
                db.execute(
                    select(func.count()).select_from(DriveAccountLsdirCache).where(
                        DriveAccountLsdirCache.account_id == acc_id
                    )
                ).scalar()
                or 0
            )
            assert remaining_after == 0
    finally:
        account_health_gatekeeper.reset()
        engine.dispose()


def test_run_strm_sync_cliff_drop_downgrades_prune_and_preserves_strm(tmp_path: Path, monkeypatch):
    Session, engine = _make_file_session(tmp_path, "strm_cliff.db")
    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(dl302_settings, "validate_strm_root_dir", lambda v: str(v))
    monkeypatch.setattr("app.core.net_safety.validate_strm_root_path", lambda p: strm_root.resolve())
    monkeypatch.setattr("app.services.drive_account_lsdir_scan.is_account_scan_running", lambda _aid: False)
    monkeypatch.setattr("app.services.dl302_strm.prewarm_dl2_urls_async", lambda *a, **k: None, raising=False)

    try:
        with Session() as db:
            acc = DriveAccount(
                name="acc_123",
                drive_type="123pan",
                cookie="dummy",
                config_json=json.dumps({"strm_scan_path": "/Movies", "lsdir_cache_path": "/Movies"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)

            upsert_drive_account_lsdir_items(
                db,
                account_id=acc_id,
                drive_type="123pan",
                parent_fid="m1",
                parent_path="/Movies",
                items=[
                    {"fid": "f1", "file_name": "KeepMe.mkv", "size": 2048, "dir": False},
                ],
            )
            dl302_row = dl302_settings.get_or_create_dl302_setting(db)
            dl302_row.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    "StrmEnabled": "true",
                    "StrmMode": "independent",
                    "StrmLayout": "account",
                    "StrmRootDir": str(strm_root),
                    "StrmPrefixURL": "http://127.0.0.1:5115",
                }
            )
            db.commit()

            # 首轮正常生成 .strm 并建立 manifest
            res1 = dl302_strm.run_strm_sync(
                db,
                mode="full",
                refresh_first=False,
                prune_orphans=False,
            )
            assert res1["ok"] is True
            assert res1["total_files"] == 1

            # 模拟下一轮刷新命中归零断崖保护
            def _fake_cliff_refresh(aid: int, **_kw):
                return scan_mod.ScanStats(
                    scanned_dirs=0,
                    cached_items=0,
                    failed_dirs=1,
                    failed_dir_paths=["/Movies"],
                    cliff_frozen_dirs=1,
                    cliff_frozen_paths=["/Movies"],
                )

            monkeypatch.setattr(
                "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
                _fake_cliff_refresh,
            )

            res2 = dl302_strm.run_strm_sync(
                db,
                mode="full",
                refresh_first=True,
                prune_orphans=True,
            )
            assert res2["ok"] is True
            assert res2["prune_orphans"] is False
            assert res2["prune_downgraded_reason"] == "cliff_drop_frozen"
            assert res2["cliff_frozen_dirs"] == 1
            assert res2["cliff_frozen_paths"] == ["/Movies"]
            assert res2["integrity"]["complete"] is False
            assert "归零断崖保护" in res2["message"]
            assert (strm_root / "acc_123" / "KeepMe.strm").is_file()
    finally:
        engine.dispose()


def test_protocol_diagnostic_snapshot_whitelist_privacy_and_cooldown(tmp_path: Path, monkeypatch):
    Session, engine = _make_file_session(tmp_path, "diag.db")
    reset_protocol_diagnostic_cooldowns()
    monkeypatch.setattr("app.services.drive_protocol_diagnostic.session_scope", lambda **_kw: Session())

    # 构造一个最小脱敏响应与模拟 requests.Session
    class _FakeResp:
        status_code = 200
        headers = {"Content-Type": "application/json; charset=utf-8"}

        def __init__(self, payload: dict[str, Any]):
            self._payload = payload
            self.text = json.dumps(payload, ensure_ascii=False)

        def json(self):
            return self._payload

    class _FakeAdapter:
        def __init__(self, cookie="", index=0, config=None, account_name="", no_login=False):
            self.config = config or {}
            self.account_name = account_name
            self._session = requests.Session()
            self._session.send = self._fake_send  # type: ignore[method-assign]

        @classmethod
        def get_config_meta(cls):
            return {
                "drive_name": "123云盘",
                "config_format": "json",
                "default_config": {"cookie": ""},
                "config_fields": [],
                "supports_sign_in": False,
                "sign_in_note": "",
            }

        @classmethod
        def resolve_runtime_config(cls, config=None, cookie=""):
            return dict(config or {})

        def _fake_send(self, req, **_kw):
            return _FakeResp(
                {
                    "code": 0,
                    "message": "ok for token=SECRET_MSG_TOKEN",
                    "data": {
                        "Next": "-1",
                        "total": 1,
                        "user_nickname": "AlicePrivateNick",
                        "list": [
                            {
                                "fid": "fid_secret_1",
                                "file_name": "Secret.Private.Movie.2026.mkv",
                                "size": 999999,
                                "dir": False,
                            }
                        ],
                    },
                }
            )

        def init(self) -> bool:
            return True

        def ls_dir(self, fid: str, max_items: int = 5):
            req = requests.Request(
                "GET",
                "https://www.123pan.com/b/api/file/list/new",
                params={"parentFileId": fid, "auth_key": "SUPER_SECRET_123", "uid": "999888"},
            ).prepare()
            resp = self._session.send(req)
            return resp.json()

        def get_download_url(self, fid: str):
            return {
                "url": "https://cdn.example.com/download/Secret.Private.Movie.2026.mkv?auth_key=DL_SECRET_XYZ",
                "headers": {"User-Agent": "MyUA", "Cookie": "UID=SECRET_COOKIE_VAL"},
            }

    try:
        with Session() as db:
            acc = DriveAccount(
                name="SecretAccountName",
                drive_type="123pan",
                cookie="SUPER_COOKIE=123456",
                config_json=json.dumps({"cookie": "SUPER_COOKIE=123456"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)

        monkeypatch.setitem(
            __import__("app.extensions.adapters.adapter_factory", fromlist=["AdapterFactory"]).AdapterFactory.ADAPTER_MAP,
            "123pan",
            _FakeAdapter,
        )

        snap = capture_drive_protocol_diagnostic_snapshot(acc_id, include_download_probe=True)
        assert snap["schema_version"] == "protocol_diag.v1"
        assert snap["diagnosis"]["status"] == "ok"
        assert snap["steps"]["ls_dir"]["strict_schema_ok"] is True
        assert snap["steps"]["download"]["file_ext"] == ".mkv"
        assert snap["steps"]["download"]["url_host"] == "cdn.example.com"
        assert snap["steps"]["download"]["header_keys"] == ["Cookie", "User-Agent"]
        assert len(snap["http_traces"]) == 1
        assert snap["http_traces"][0]["request"]["query_keys"] == {
            "parentFileId": "<str:1>",
            "auth_key": "<str:16>",
            "uid": "<str:6>",
        }

        dumped = json.dumps(snap, ensure_ascii=False)
        for forbidden in (
            "SUPER_SECRET_123",
            "DL_SECRET_XYZ",
            "SECRET_COOKIE_VAL",
            "SECRET_MSG_TOKEN",
            "Secret.Private.Movie",
            "AlicePrivateNick",
            "SecretAccountName",
            "999888",
            "SUPER_COOKIE",
        ):
            assert forbidden not in dumped, f"敏感信息泄露: {forbidden}"

        # 60s 内二次调用必被冷却拦截（429 DRIVE_PROTOCOL_DIAG_COOLDOWN）
        with pytest.raises(ApiError) as exc_info:
            capture_drive_protocol_diagnostic_snapshot(acc_id)
        assert exc_info.value.code == "DRIVE_PROTOCOL_DIAG_COOLDOWN"
        assert exc_info.value.http_status == 429

        # 校验协议改版（list -> fileList）会被诊断为 protocol_drift
        reset_protocol_diagnostic_cooldowns()
        monkeypatch.setattr(
            _FakeAdapter,
            "ls_dir",
            lambda self, fid, max_items=5: {"code": 0, "data": {"fileList": []}},
        )
        drift_snap = capture_drive_protocol_diagnostic_snapshot(acc_id, include_download_probe=False)
        assert drift_snap["diagnosis"]["status"] == "protocol_drift"
        assert drift_snap["diagnosis"]["failed_stage"] == "ls_dir"
        assert drift_snap["steps"]["ls_dir"]["strict_schema_ok"] is False

        # 校验骨架提取与白名单函数本身
        sk = extract_json_schema_skeleton({"a": [1, 2], "b": {"c": "hello"}})
        assert sk == {"a": {"_type": "list", "_len": 2, "_item_schema": "int"}, "b": {"c": "str"}}
        wf = extract_whitelisted_status_fields({"code": 0, "user": "Bob", "data": {"total": 5, "cookie": "raw"}})
        assert wf == {"code": 0, "data.total": 5}
    finally:
        reset_protocol_diagnostic_cooldowns()
        engine.dispose()


def test_three_way_reconcile_path_parity_and_external_strm_protection(tmp_path: Path, monkeypatch):
    """验证三方对账与 reconcile_orphan_strm_files 路径归一化口径一致，并排除外部非 /dl2/ .strm。"""
    from app.services.three_way_reconcile import build_three_way_reconcile

    Session, engine = _make_file_session(tmp_path, "reconcile_parity.db")
    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(dl302_settings, "validate_strm_root_dir", lambda v: str(v))
    monkeypatch.setattr("app.core.net_safety.validate_strm_root_path", lambda p: strm_root.resolve())
    monkeypatch.setattr("app.services.dl302_strm.prewarm_dl2_urls_async", lambda *a, **k: None, raising=False)

    try:
        with Session() as db:
            acc = DriveAccount(
                name="115",
                drive_type="115",
                cookie="UID=1; CID=2; SEID=3",
                config_json=json.dumps({"strm_scan_path": "/电视剧", "lsdir_cache_path": "/电视剧"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)

            # 含尾部空格子目录（_safe_strm_path_parts 会清洗为 "剧情"）
            upsert_drive_account_lsdir_items(
                db,
                account_id=acc_id,
                drive_type="115",
                parent_fid="d_show",
                parent_path="/电视剧/日韩剧/剧情 /奇巧计程车的路线 (2024)/Season 01",
                items=[
                    {"fid": "ep1", "file_name": "奇巧计程车的路线.2024.S01E01.mkv", "size": 4096, "dir": False},
                    {"fid": "ep2", "file_name": "奇巧计程车的路线.2024.S01E02.mkv", "size": 4096, "dir": False},
                ],
            )
            dl302_row = dl302_settings.get_or_create_dl302_setting(db)
            dl302_row.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    "StrmEnabled": "true",
                    "StrmMode": "independent",
                    "StrmLayout": "account",
                    "StrmRootDir": str(strm_root),
                    "StrmPrefixURL": "http://127.0.0.1:5115",
                }
            )
            db.commit()

            res_sync = dl302_strm.run_strm_sync(db, mode="full", refresh_first=False, prune_orphans=False)
            assert res_sync["ok"] is True
            assert res_sync["total_files"] == 2

            # 额外放置一个外部 OpenList 产生的非 /dl2/ .strm，确认不被三方对账误报为孤儿
            ext_strm = strm_root / "external_openlist" / "Other.strm"
            ext_strm.parent.mkdir(parents=True, exist_ok=True)
            ext_strm.write_text("http://openlist.local:5244/d/Movies/Other.mkv\n", encoding="utf-8")

            report = build_three_way_reconcile(db, sample_limit=100)
            assert report["summary"]["missing_strm_count"] == 0
            assert report["summary"]["orphan_strm_count"] == 0
            assert report["summary"]["skipped_unmanaged_external"] == 1
    finally:
        engine.dispose()


def test_strm_scrape_targeted_filters_and_apply_to_dir_rematch(tmp_path: Path, monkeypatch):
    """验证 STRM 刮削 SQL 定向过滤（statuses/only_missing_nfo/q/locked）与同剧整目录重匹配。"""
    from app.models.strm_scrape import StrmScrapeItem
    from app.services.strm_scrape import scraper

    Session, engine = _make_file_session(tmp_path, "scrape_targeted.db")
    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)

    try:
        with Session() as db:
            rows = [
                StrmScrapeItem(
                    rel_path="115/剧集/奇巧计程车/Season 01/S01E01.strm",
                    file_name="S01E01.strm",
                    dir_rel="115/剧集/奇巧计程车/Season 01",
                    media_type="tv",
                    title="奇巧计程车",
                    season=1,
                    episode=1,
                    status="doubt",
                    has_nfo=False,
                    locked=False,
                ),
                StrmScrapeItem(
                    rel_path="115/剧集/奇巧计程车/Season 01/S01E02.strm",
                    file_name="S01E02.strm",
                    dir_rel="115/剧集/奇巧计程车/Season 01",
                    media_type="tv",
                    title="奇巧计程车",
                    season=1,
                    episode=2,
                    status="failed",
                    has_nfo=False,
                    locked=False,
                ),
                StrmScrapeItem(
                    rel_path="115/剧集/奇巧计程车/Season 02/S02E01.strm",
                    file_name="S02E01.strm",
                    dir_rel="115/剧集/奇巧计程车/Season 02",
                    media_type="tv",
                    title="奇巧计程车",
                    season=2,
                    episode=1,
                    status="doubt",
                    has_nfo=False,
                    locked=False,
                ),
                StrmScrapeItem(
                    rel_path="115/电影/无间道/无间道.strm",
                    file_name="无间道.strm",
                    dir_rel="115/电影/无间道",
                    media_type="movie",
                    title="无间道",
                    status="scraped",
                    has_nfo=True,
                    locked=True,
                ),
            ]
            db.add_all(rows)
            db.commit()
            for r in rows:
                db.refresh(r)

            # 1. list_items 逗号多状态与 locked 筛选
            res_df = scraper.list_items(db, status="doubt,failed")
            assert res_df["total"] == 3
            res_locked = scraper.list_items(db, locked=True)
            assert res_locked["total"] == 1
            assert res_locked["items"][0].title == "无间道"

            # 2. scrape_items 定向仅补刮 failed 项（不拉取其他 3 条）
            captured_ids: list[int] = []

            def _fake_process_group(group, **_kw):
                from app.services.strm_scrape.batch_engine import ScrapeItemOutcome

                outs = []
                for it in group.items:
                    captured_ids.append(int(it.id))
                    outs.append(
                        ScrapeItemOutcome(
                            item_id=int(it.id),
                            rel_path=it.rel_path,
                            outcome="scraped",
                            status="scraped",
                            has_nfo=True,
                        )
                    )
                return {"outcomes": outs, "cache_hits": 0, "api_calls": 0, "stopped": False}

            monkeypatch.setattr("app.services.strm_scrape.batch_engine.process_work_group", _fake_process_group)
            res_run = scraper.scrape_items(
                db,
                statuses=["failed"],
                only_missing_nfo=True,
                strm_root=str(strm_root),
            )
            assert res_run["total"] == 1
            assert captured_ids == [int(rows[1].id)]

            # 3. rematch_item apply_to_dir=True 覆盖同剧（跨 Season 01 / Season 02 共 3 集）且保留各自季/集号
            updated, _ = scraper.rematch_item(
                db,
                int(rows[0].id),
                media_type="tv",
                tmdb_id=123456,
                title="奇巧计程车",
                year=2021,
                season=1,
                episode=1,
                lock=True,
                rescrape=False,
                apply_to_dir=True,
            )
            assert updated is not None
            assert getattr(updated, "_applied_count", 0) == 3
            db.commit()

            refreshed = {r.rel_path: r for r in db.scalars(select(StrmScrapeItem)).all()}
            assert refreshed["115/剧集/奇巧计程车/Season 01/S01E01.strm"].tmdb_id == 123456
            assert refreshed["115/剧集/奇巧计程车/Season 01/S01E02.strm"].tmdb_id == 123456
            assert refreshed["115/剧集/奇巧计程车/Season 01/S01E02.strm"].episode == 2
            assert refreshed["115/剧集/奇巧计程车/Season 02/S02E01.strm"].tmdb_id == 123456
            assert refreshed["115/剧集/奇巧计程车/Season 02/S02E01.strm"].season == 2
            assert refreshed["115/剧集/奇巧计程车/Season 02/S02E01.strm"].locked is True
            # 无关电影不受影响
            assert refreshed["115/电影/无间道/无间道.strm"].tmdb_id is None
    finally:
        engine.dispose()


# ==================== Batch P0 对抗回归测试（F-B01 ~ F-B04, F-M01 ~ F-M03, F-M09, F-M10） ====================


def test_p0_fb01_rematch_apply_to_dir_guardrails_and_s00_cross_season(tmp_path: Path):
    """F-B01: 扁平电影目录、账号根、TV/Season 01、含非季子目录、已锁定异作品兄弟项均受保护；合法同剧含 S00 正常跨季重匹配。"""
    from app.models.strm_scrape import StrmScrapeItem
    from app.services.strm_scrape import scraper

    Session, engine = _make_file_session(tmp_path, "p0_fb01.db")
    try:
        with Session() as db:
            items = [
                # 1) 扁平电影目录
                StrmScrapeItem(rel_path="115/Movies/FilmA.strm", file_name="FilmA.strm", dir_rel="115/Movies", media_type="movie", title="FilmA", tmdb_id=101, status="doubt", locked=False),
                StrmScrapeItem(rel_path="115/Movies/FilmB.strm", file_name="FilmB.strm", dir_rel="115/Movies", media_type="movie", title="FilmB", tmdb_id=102, status="scraped", locked=True),
                # 2) 账号根散片
                StrmScrapeItem(rel_path="115/Stray.S01E01.strm", file_name="Stray.S01E01.strm", dir_rel="115", media_type="tv", title="Stray", season=1, episode=1, status="doubt", locked=False),
                # 3) 二级目录 TV/Season 01 剥季后为单段 "TV"
                StrmScrapeItem(rel_path="TV/Season 01/S01E01.strm", file_name="S01E01.strm", dir_rel="TV/Season 01", media_type="tv", title="ShowX", season=1, episode=1, status="doubt", locked=False),
                StrmScrapeItem(rel_path="TV/OtherShow/Season 01/S01E01.strm", file_name="S01E01.strm", dir_rel="TV/OtherShow/Season 01", media_type="tv", title="OtherShow", tmdb_id=200, season=1, episode=1, status="scraped", locked=True),
                # 4) 二段父分类目录下同时存在非季子目录
                StrmScrapeItem(rel_path="115/TV/Season 01/S01E01.strm", file_name="S01E01.strm", dir_rel="115/TV/Season 01", media_type="tv", title="CatShow", season=1, episode=1, status="doubt", locked=False),
                StrmScrapeItem(rel_path="115/TV/AnotherShow/Season 01/S01E01.strm", file_name="S01E01.strm", dir_rel="115/TV/AnotherShow/Season 01", media_type="tv", title="AnotherShow", tmdb_id=300, season=1, episode=1, status="scraped", locked=True),
                # 5) 合法单剧多季目录（含 S00 + 一条已锁定异 TMDB 项）
                StrmScrapeItem(rel_path="115/TV/ShowA/Season 01/S01E01.strm", file_name="S01E01.strm", dir_rel="115/TV/ShowA/Season 01", media_type="tv", title="ShowA", season=1, episode=1, status="doubt", locked=False),
                StrmScrapeItem(rel_path="115/TV/ShowA/Season 02/S02E03.strm", file_name="S02E03.strm", dir_rel="115/TV/ShowA/Season 02", media_type="tv", title="ShowA", season=2, episode=3, status="failed", locked=False),
                StrmScrapeItem(rel_path="115/TV/ShowA/Season 00/S00E01.strm", file_name="S00E01.strm", dir_rel="115/TV/ShowA/Season 00", media_type="tv", title="ShowA", season=0, episode=1, status="doubt", locked=False),
                StrmScrapeItem(rel_path="115/TV/ShowA/Season 01/S01E99.strm", file_name="S01E99.strm", dir_rel="115/TV/ShowA/Season 01", media_type="tv", title="ManualSpecial", tmdb_id=55555, season=1, episode=99, status="scraped", locked=True),
            ]
            db.add_all(items)
            db.commit()
            by_rel = {r.rel_path: r for r in items}

            # Case 1a: 电影模式 apply_to_dir=True 被强制忽略
            u1, _ = scraper.rematch_item(db, int(by_rel["115/Movies/FilmA.strm"].id), media_type="movie", tmdb_id=777, title="FilmA-Fixed", rescrape=False, apply_to_dir=True)
            assert getattr(u1, "_applied_count", 0) == 1
            # Case 1b: 即使传 media_type="tv"，扁平目录含其他 movie 项也拒绝扩散
            u1b, _ = scraper.rematch_item(db, int(by_rel["115/Movies/FilmA.strm"].id), media_type="tv", tmdb_id=778, title="WrongTV", rescrape=False, apply_to_dir=True)
            assert getattr(u1b, "_applied_count", 0) == 1
            assert by_rel["115/Movies/FilmB.strm"].tmdb_id == 102
            assert by_rel["115/Movies/FilmB.strm"].locked is True

            # Case 2: 账号根散片（1 段）拒绝扩散
            u2, _ = scraper.rematch_item(db, int(by_rel["115/Stray.S01E01.strm"].id), media_type="tv", tmdb_id=999, title="StrayFixed", rescrape=False, apply_to_dir=True)
            assert getattr(u2, "_applied_count", 0) == 1
            assert by_rel["115/Movies/FilmB.strm"].tmdb_id == 102

            # Case 3: TV/Season 01 剥季后剩单段 "TV" -> 拒绝扩散至 TV/OtherShow
            u3, _ = scraper.rematch_item(db, int(by_rel["TV/Season 01/S01E01.strm"].id), media_type="tv", tmdb_id=888, title="ShowXFixed", rescrape=False, apply_to_dir=True)
            assert getattr(u3, "_applied_count", 0) == 1
            assert by_rel["TV/OtherShow/Season 01/S01E01.strm"].tmdb_id == 200

            # Case 4: 115/TV 下存在非季子目录 AnotherShow -> 拒绝扩散
            u4, _ = scraper.rematch_item(db, int(by_rel["115/TV/Season 01/S01E01.strm"].id), media_type="tv", tmdb_id=889, title="CatShowFixed", rescrape=False, apply_to_dir=True)
            assert getattr(u4, "_applied_count", 0) == 1
            assert by_rel["115/TV/AnotherShow/Season 01/S01E01.strm"].tmdb_id == 300

            # Case 5: 合法 ShowA 跨 Season 01 / Season 02 / Season 00 重匹配，且跳过已锁定异 tmdb_id 兄弟项
            u5, _ = scraper.rematch_item(db, int(by_rel["115/TV/ShowA/Season 01/S01E01.strm"].id), media_type="tv", tmdb_id=66666, title="ShowA-Fixed", year=2024, season=1, episode=1, lock=True, rescrape=False, apply_to_dir=True)
            assert getattr(u5, "_applied_count", 0) == 3
            assert by_rel["115/TV/ShowA/Season 01/S01E01.strm"].tmdb_id == 66666
            assert by_rel["115/TV/ShowA/Season 02/S02E03.strm"].tmdb_id == 66666
            assert by_rel["115/TV/ShowA/Season 02/S02E03.strm"].season == 2
            assert by_rel["115/TV/ShowA/Season 02/S02E03.strm"].episode == 3
            assert by_rel["115/TV/ShowA/Season 00/S00E01.strm"].tmdb_id == 66666
            assert by_rel["115/TV/ShowA/Season 00/S00E01.strm"].season == 0
            assert by_rel["115/TV/ShowA/Season 00/S00E01.strm"].episode == 1
            # 已锁定且不同 tmdb_id 的兄弟项必须原样保留
            assert by_rel["115/TV/ShowA/Season 01/S01E99.strm"].tmdb_id == 55555
            assert by_rel["115/TV/ShowA/Season 01/S01E99.strm"].title == "ManualSpecial"
            assert by_rel["115/TV/ShowA/Season 01/S01E99.strm"].locked is True
    finally:
        engine.dispose()


def test_p0_fb02_fm01_fm02_fm03_protocol_diagnostic_rotation_route_stage3_stream_and_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """F-B02/F-M01/F-M02/F-M03: 旋转 refresh_token 正常落库、路由无 get_db、Stage 3 真实直链分派、流式防 OOM、隐私脱敏闭环。"""
    from app.api.routes import drive_accounts as drive_accounts_route
    from app.db.session import get_db
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.runtime.adapter_credential_store import persist_adapter_runtime_config
    from app.services.drive_protocol_diagnostic import _sanitize_request_path

    # 1) F-M01: 校验 protocol-diagnostic 路由依赖树不含 get_db
    target_route = next(
        r for r in drive_accounts_route.router.routes if getattr(r, "path", "").endswith("/protocol-diagnostic")
    )

    def _collect_dep_calls(dependant) -> set[Any]:
        calls = {dependant.call}
        for sub in getattr(dependant, "dependencies", []) or []:
            calls.update(_collect_dep_calls(sub))
        return calls

    dep_calls = _collect_dep_calls(target_route.dependant)
    assert get_db not in dep_calls

    # 2) F-B02 + F-M02 + F-M03: 旋转 refresh_token 持久化、Stage 3 真实方法、stream=True 禁读 body、隐私脱敏
    Session, engine = _make_file_session(tmp_path, "p0_diag_full.db")
    reset_protocol_diagnostic_cooldowns()
    account_health_gatekeeper.reset()
    monkeypatch.setattr("app.services.drive_protocol_diagnostic.session_scope", lambda **_kw: Session())
    monkeypatch.setattr("app.extensions.runtime.adapter_credential_store.SessionLocal", Session)
    cleared_cache_calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        AdapterFactory,
        "clear_cache",
        classmethod(lambda cls, drive_type=None, account_name=None: cleared_cache_calls.append((drive_type, account_name))),
    )

    stream_body_read_called = False
    stage3_called_kwargs: list[dict[str, Any]] = []

    class _StreamBombResp:
        status_code = 200
        headers = {"Content-Type": "application/octet-stream", "Content-Length": str(50 * 1024 * 1024)}

        def json(self):
            nonlocal stream_body_read_called
            stream_body_read_called = True
            raise AssertionError("stream response must never call .json()")

        @property
        def text(self):
            nonlocal stream_body_read_called
            stream_body_read_called = True
            raise AssertionError("stream response must never read .text")

    class _JsonResp:
        status_code = 200
        headers = {"Content-Type": "application/json; charset=utf-8"}

        def __init__(self, payload: dict[str, Any]):
            self._payload = payload
            self.text = json.dumps(payload, ensure_ascii=False)

        def json(self):
            return self._payload

    class _Rotating115Adapter:
        def __init__(self, cookie="", index=0, config=None, account_name="", no_login=False):
            self.config = dict(config or {})
            self.account_name = account_name
            self._session = requests.Session()
            self._session.send = self._fake_send  # type: ignore[method-assign]

        @classmethod
        def get_config_meta(cls):
            return {
                "drive_name": "115网盘",
                "config_format": "json",
                "default_config": {"open_refresh_token": ""},
                "config_fields": [],
                "supports_sign_in": False,
                "sign_in_note": "",
            }

        @classmethod
        def resolve_runtime_config(cls, config=None, cookie=""):
            return dict(config or {})

        def export_runtime_config(self):
            return dict(self.config)

        def _fake_send(self, req, **kw):
            if kw.get("stream") or "stream-probe" in str(req.url):
                return _StreamBombResp()
            return _JsonResp(
                {
                    "code": 0,
                    "message": "err auth_key=AK_LEAK&sign=SIGN_LEAK BDUSS=BDUSS_LEAK __pus=PUS_LEAK http://alice:pw@192.168.1.99:7890",
                    "data": {
                        "987654321": {"nested": "val"},
                        "list": [
                            {
                                "fid": "f115_1",
                                "pick_code": "pc_real_001",
                                "file_name": "Private.Movie.2026.mkv",
                                "size": 4096,
                                "dir": False,
                            }
                        ],
                    },
                }
            )

        def init(self) -> bool:
            # 模拟一次性旋转 refresh_token 并通过真实 persist_adapter_runtime_config 写库
            self.config["open_refresh_token"] = "ROTATED_REFRESH_TOK_NEW"
            ok_persist = persist_adapter_runtime_config("115", self.account_name, self.config)
            assert ok_persist is True, "ephemeral_preview_credential_guard must not drop production refresh_token"
            return True

        def ls_dir(self, fid: str, max_items: int = 5):
            req = requests.Request(
                "GET",
                "https://proapi.115.com/open/ufile/987654321/Private.Movie.2026.mkv/eyJhbGciOiJIUzI1NiJ9.payload.sig/%E7%94%B5%E5%BD%B1",
                params={"cid": fid, "auth_key": "AK_Q_LEAK"},
            ).prepare()
            resp = self._session.send(req)
            # 顺便模拟带 stream=True 的大文件探链
            stream_req = requests.Request("GET", "https://cdn.115.com/stream-probe").prepare()
            self._session.send(stream_req, stream=True)
            return resp.json()

        def get_download_url_by_fid(self, file_id: str, user_agent: str = "", pickcode: str = ""):
            stage3_called_kwargs.append({"file_id": file_id, "user_agent": user_agent, "pickcode": pickcode})
            return "https://cdn115.example.com/dl/Private.Movie.2026.mkv?auth_key=DL_SECRET_115&sign=SIGN_DL"

    try:
        with Session() as db:
            acc = DriveAccount(
                name="Prod115Account",
                drive_type="115",
                cookie="UID=111_LEAK; CID=222_LEAK",
                config_json=json.dumps({"open_refresh_token": "OLD_REFRESH_TOK"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)

        monkeypatch.setitem(AdapterFactory.ADAPTER_MAP, "115", _Rotating115Adapter)
        snap = capture_drive_protocol_diagnostic_snapshot(acc_id, include_download_probe=True)

        # 验证 F-B02：新旋转 refresh_token 已真正持久化到 DB 且触发精准 clear_cache
        with Session() as db:
            reloaded = db.get(DriveAccount, acc_id)
            assert reloaded is not None
            assert "ROTATED_REFRESH_TOK_NEW" in str(reloaded.config_json or "")
        assert ("115", "Prod115Account") in cleared_cache_calls

        # 验证 F-M02：Stage 3 真实调用了 get_download_url_by_fid 且透传 pickcode，stream=True 未读 body
        assert len(stage3_called_kwargs) == 1
        assert stage3_called_kwargs[0]["file_id"] == "f115_1"
        assert stage3_called_kwargs[0]["pickcode"] == "pc_real_001"
        assert snap["steps"]["download"]["attempted"] is True
        assert snap["steps"]["download"]["ok"] is True
        assert snap["steps"]["download"]["url_host"] == "cdn115.example.com"
        assert stream_body_read_called is False
        assert any(t["response"]["body_kind"] == "stream_skipped" for t in snap["http_traces"])

        # 验证 F-M03：动态数字键归一、路径敏感段打码、错误/状态字段零泄露
        assert "<dynamic_key>" in json.dumps(snap["steps"]["ls_dir"]["listing_schema_skeleton"])
        assert "987654321" not in _sanitize_request_path("/open/ufile/987654321/Private.Movie.2026.mkv/eyJ.a.b/%E7%94%B5")
        dumped = json.dumps(snap, ensure_ascii=False)
        for secret in (
            "Prod115Account",
            "AK_LEAK",
            "SIGN_LEAK",
            "BDUSS_LEAK",
            "PUS_LEAK",
            "alice",
            "192.168.1.99",
            "Private.Movie.2026.mkv",
            "eyJhbGciOiJIUzI1NiJ9",
            "%E7%94%B5%E5%BD%B1",
            "987654321",
            "DL_SECRET_115",
            "SIGN_DL",
            "OLD_REFRESH_TOK",
            "ROTATED_REFRESH_TOK_NEW",
        ):
            assert secret not in dumped, f"协议诊断快照泄露敏感信息: {secret}"

        # 验证 F-M03：AccountHealthGatekeeper.record_protocol_drift 入口强制脱敏 last_reason
        account_health_gatekeeper.record_protocol_drift(
            "acc:1",
            drive_type="115",
            channel="web",
            reason='err auth_key=AK_RAW; "client_secret": "CS_RAW"; BDUSS=BDUSS_RAW; http://bob:pw@10.0.0.5:7890',
        )
        drift_rows = account_health_gatekeeper.snapshot_protocol_drift()
        drift_dump = json.dumps(drift_rows, ensure_ascii=False)
        for leak in ("AK_RAW", "CS_RAW", "BDUSS_RAW", "bob", "10.0.0.5"):
            assert leak not in drift_dump, f"last_reason 泄露敏感信息: {leak}"

        # 验证 F-M02：无单文件直链方法（如 baidu）返回 skipped_reason="unsupported_by_drive"
        reset_protocol_diagnostic_cooldowns()

        class _NoDownloadBaiduAdapter:
            def __init__(self, cookie="", index=0, config=None, account_name="", no_login=False):
                self.account_name = account_name

            @classmethod
            def get_config_meta(cls):
                return {"drive_name": "百度网盘", "config_format": "json", "default_config": {}, "config_fields": []}

            @classmethod
            def resolve_runtime_config(cls, config=None, cookie=""):
                return dict(config or {})

            def init(self) -> bool:
                return True

            def ls_dir(self, fid: str, max_items: int = 5):
                assert fid == "/"
                return {"code": 0, "data": {"list": [{"fid": "/Movies/A.mkv", "file_name": "A.mkv", "dir": False}]}}

        with Session() as db:
            b_acc = DriveAccount(name="BaiduProd", drive_type="baidu", cookie="BDUSS=x", config_json="{}", enabled=True)
            db.add(b_acc)
            db.commit()
            db.refresh(b_acc)
            b_id = int(b_acc.id)

        monkeypatch.setitem(AdapterFactory.ADAPTER_MAP, "baidu", _NoDownloadBaiduAdapter)
        b_snap = capture_drive_protocol_diagnostic_snapshot(b_id, include_download_probe=True)
        assert b_snap["steps"]["download"]["attempted"] is False
        assert b_snap["steps"]["download"]["skipped_reason"] == "unsupported_by_drive"
    finally:
        reset_protocol_diagnostic_cooldowns()
        account_health_gatekeeper.reset()
        engine.dispose()


def test_p0_fb03_fb04_schema_drift_batch_freeze_and_real_adapters_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F-B03/F-B04: 字段改版非空 list 在 persist_dir_batch_in_single_tx 抛 ProtocolDriftError 保留原 15 条缓存；真实多盘适配器缺核心键不返伪空成功。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.extensions.adapters.aliyun_adapter import AliyunAdapter, AliyunToken
    from app.extensions.adapters.baidu_adapter import BaiduAdapter
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
    from app.extensions.adapters.guangya_adapter import GuangyaAdapter
    from app.extensions.adapters.pan123_adapter import Pan123Adapter
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.extensions.adapters.uc_adapter import UCAdapter
    from app.extensions.adapters.xunlei_adapter import XunleiAdapter
    from app.services.lsdir_engine.pipeline import PendingDirPersist, persist_dir_batch_in_single_tx

    # 1) F-B03: persist_dir_batch_in_single_tx 拦截字段改版非空 list，保留全部 15 条旧缓存
    Session, engine = _make_file_session(tmp_path, "p0_fb03.db")
    monkeypatch.setattr("app.services.lsdir_engine.pipeline.SessionLocal", Session)
    try:
        with Session() as db:
            acc = DriveAccount(name="p0-123", drive_type="123pan", cookie="x", config_json="{}", enabled=True)
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)
            upsert_drive_account_lsdir_items(
                db,
                account_id=acc_id,
                drive_type="123pan",
                parent_fid="d_mv",
                parent_path="/Movies",
                items=[{"fid": f"f{i}", "file_name": f"Movie{i}.mkv", "size": 1024, "dir": False} for i in range(15)],
            )
            db.commit()

        entry = PendingDirPersist(
            parent_fid="d_mv",
            parent_path="/Movies",
            raw_items=[{"fileIdV2": "1", "titleV2": "Movie0.mkv"}],
            scanned_at=datetime.now(timezone.utc).replace(tzinfo=None),
            spec=SimpleNamespace(recursive=True),
            visited_key=("d_mv", True),
        )
        with pytest.raises(ProtocolDriftError) as exc_info:
            persist_dir_batch_in_single_tx(account_id=acc_id, drive_type="123pan", entries=[entry])
        assert exc_info.value.reason == "item_schema_drift"

        with Session() as db:
            rem = int(
                db.execute(
                    select(func.count()).select_from(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc_id)
                ).scalar()
                or 0
            )
            assert rem == 15
    finally:
        engine.dispose()

    # 2) F-B04: 真实 10 家网盘适配器遇上游核心列表键缺失 / data: null 绝不返回 code=0 伪空目录
    # 123pan Web 缺 InfoList
    p123 = Pan123Adapter(cookie="authorization=Bearer tok", no_login=True)
    with patch.object(p123, "_ensure_login", return_value=True), patch.object(
        p123, "_request", return_value={"code": 0, "data": {"fileList": []}}
    ):
        res_123 = p123.ls_dir("0")
    assert res_123["code"] != 0 and res_123.get("protocol_drift") is True
    with pytest.raises(ProtocolDriftError):
        extract_listing_items_strict("ls_dir", res_123, drive_type="123pan", channel="web")

    # Quark data: null
    qk = QuarkAdapter(cookie="__puus=t", no_login=True)
    with patch.object(qk, "_send_request", return_value=SimpleNamespace(json=lambda: {"code": 0, "data": None})):
        res_qk = qk.ls_dir("0")
    assert res_qk["code"] != 0 and res_qk.get("protocol_drift") is True
    with pytest.raises(ProtocolDriftError):
        extract_listing_items_strict("ls_dir", res_qk, drive_type="quark", channel="web")

    # UC 缺 data.list
    uc = UCAdapter(cookie="__puus=t", no_login=True)
    with patch.object(uc, "_send_request", return_value=SimpleNamespace()), patch.object(
        uc, "_safe_json", return_value={"code": 0, "data": {"items": []}}
    ):
        res_uc = uc.ls_dir("0")
    assert res_uc["code"] != 0 and res_uc.get("protocol_drift") is True

    # 115 Web 缺 data 列表
    c115 = Cloud115Adapter(cookie="UID=1; CID=2; SEID=3", no_login=True)
    with patch.object(c115, "_request", return_value=SimpleNamespace()), patch.object(
        c115, "_safe_json", return_value={"state": True, "files": []}
    ):
        res_115 = c115.ls_dir("0")
    assert res_115["code"] != 0 and res_115.get("protocol_drift") is True

    # Aliyun v3 缺 items
    ali = AliyunAdapter(config={}, no_login=True)
    ali._token = AliyunToken({"access_token": "t", "refresh_token": "r", "default_drive_id": "d1", "expires_in": 3600})
    with patch.object(ali, "_ensure_token_valid", return_value=True), patch.object(
        ali, "_request", return_value=SimpleNamespace()
    ), patch.object(ali, "_check_response", return_value={"files": []}):
        res_ali = ali.ls_dir("0")
    assert res_ali["code"] != 0 and res_ali.get("protocol_drift") is True

    # Cloud189 子目录 fileListAO 缺 folderList/fileList
    c189 = Cloud189Adapter.__new__(Cloud189Adapter)
    c189._ensure_login = lambda: None
    c189._map_root_fid = lambda fid: "12345"
    c189._has_api_error = lambda j: False
    c189._request_json = lambda *a, **k: {"res_code": 0, "fileListAO": {"count": 0}}
    res_189 = c189.ls_dir("12345")
    assert res_189["code"] != 0 and res_189.get("protocol_drift") is True

    # Cloud139 缺 items/fileList
    c139 = Cloud139Adapter.__new__(Cloud139Adapter)
    c139._list_disk_dir = lambda *a, **k: {"records": []}
    res_139 = c139.ls_dir("/")
    assert res_139["code"] != 0 and res_139.get("protocol_drift") is True

    # Baidu 缺 list
    bd = BaiduAdapter(cookie="BDUSS=x", no_login=True)
    bd._session = requests.Session()
    with patch.object(bd, "_api_list", return_value={"errno": 0, "files": []}):
        res_bd = bd.ls_dir("/")
    assert res_bd["code"] != 0 and res_bd.get("protocol_drift") is True

    # Xunlei 缺 files
    xl = XunleiAdapter(config={}, no_login=True)
    with patch.object(xl, "_ensure_tokens_valid", return_value=True), patch.object(
        xl, "_request", return_value={"items": []}
    ), patch.object(xl, "_has_error", return_value=False):
        res_xl = xl.ls_dir("0")
    assert res_xl["code"] != 0 and res_xl.get("protocol_drift") is True

    # Guangya data: null
    gy = GuangyaAdapter.__new__(GuangyaAdapter)
    gy._ensure_login = lambda: None
    gy._normalize_root_parent_id = lambda p: ""
    gy._client = SimpleNamespace(fs_files=lambda **kw: {"code": 0, "data": None})
    res_gy = gy.ls_dir("0")
    assert res_gy["code"] != 0 and res_gy.get("protocol_drift") is True


def test_p0_fm09_fm10_invalid_filters_and_queued_cancel_no_deadlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F-M09/F-M10: 无效/空 statuses/item_ids 命中 0 条不退化全库；submit_scrape_job 排队取消不死锁 _PROGRESS['running']；rematch >30 集透传 strm_root 与检测 reused。"""
    import threading

    from pydantic import ValidationError

    from app.models.strm_scrape import StrmScrapeItem
    from app.schemas.strm_scrape import StrmScrapeRunIn
    from app.services.background_jobs import background_job_manager
    from app.services.strm_scrape import scraper

    # 1) Schema 拒绝非法 status
    with pytest.raises(ValidationError):
        StrmScrapeRunIn(statuses=["typo_status"])  # type: ignore[list-item]

    Session, engine = _make_file_session(tmp_path, "p0_fm09_fm10.db")
    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)
    try:
        with Session() as db:
            db.add_all(
                [
                    StrmScrapeItem(rel_path="115/M/A.strm", file_name="A.strm", dir_rel="115/M", media_type="movie", title="A", status="scraped", has_nfo=True),
                    StrmScrapeItem(rel_path="115/M/B.strm", file_name="B.strm", dir_rel="115/M", media_type="movie", title="B", status="doubt", has_nfo=False),
                ]
            )
            db.commit()

            # list_items 非法 status 返回 0 条
            res_list_bad = scraper.list_items(db, status="invalid_status")
            assert res_list_bad["total"] == 0
            assert res_list_bad["items"] == []

            # scrape_items 显式传入无效 statuses / 空 statuses / 空 item_ids 均命中 0 条
            r_bad_status = scraper.scrape_items(db, statuses=["typo_status"], mode="overwrite", strm_root=str(strm_root))
            assert r_bad_status["total"] == 0
            r_empty_status = scraper.scrape_items(db, statuses=[], mode="overwrite", strm_root=str(strm_root))
            assert r_empty_status["total"] == 0
            r_empty_ids = scraper.scrape_items(db, item_ids=[], mode="overwrite", strm_root=str(strm_root))
            assert r_empty_ids["total"] == 0

            # rematch_item >30 集分支：透传 strm_root 并检测 submit_scrape_job reused=True -> deferred_rescrape=True
            eps = [
                StrmScrapeItem(
                    rel_path=f"115/TV/LongShow/Season 01/S01E{i:02d}.strm",
                    file_name=f"S01E{i:02d}.strm",
                    dir_rel="115/TV/LongShow/Season 01",
                    media_type="tv",
                    title="LongShow",
                    season=1,
                    episode=i,
                    status="doubt",
                    has_nfo=False,
                    locked=False,
                )
                for i in range(1, 35)
            ]
            db.add_all(eps)
            db.commit()
            for e in eps:
                db.refresh(e)

            captured_submit_kw: dict[str, Any] = {}
            monkeypatch.setattr(scraper, "_scrape_single", lambda *_a, **_kw: "scraped")
            monkeypatch.setattr(
                scraper,
                "submit_scrape_job",
                lambda **kw: captured_submit_kw.update(kw) or {"ok": True, "async": True, "reused": True},
            )
            u_long, _ = scraper.rematch_item(
                db,
                int(eps[0].id),
                media_type="tv",
                tmdb_id=98765,
                title="LongShowFixed",
                rescrape=True,
                strm_root=str(strm_root),
                apply_to_dir=True,
            )
            assert u_long is not None
            assert getattr(u_long, "_applied_count", 0) == 34
            assert getattr(u_long, "_deferred_rescrape", False) is True
            assert captured_submit_kw.get("strm_root") == str(strm_root)
            assert len(captured_submit_kw.get("item_ids") or []) == 33

        # 2) F-M10: submit_scrape_job 在 BackgroundJobManager 排队阶段被取消后，_PROGRESS["running"] 必复位为 False
        monkeypatch.undo()
        blocker_started = threading.Event()
        blocker_release = threading.Event()

        def _hold_slot(_ctx):
            blocker_started.set()
            blocker_release.wait(timeout=5.0)

        hold_job = background_job_manager.submit(
            "nfo_backfill",
            _hold_slot,
            name="test_hold_nfo_slot",
            max_concurrency=1,
            stoppable=True,
        )
        assert blocker_started.wait(timeout=3.0)
        try:
            sub = scraper.submit_scrape_job(item_ids=[1], strm_root=str(strm_root))
            assert sub["reused"] is False
            jid = sub["job_id"]
            assert scraper.get_progress()["running"] is True
            # 在排队阶段取消该作业
            background_job_manager.cancel("nfo_backfill", jid)
            assert scraper.get_progress()["running"] is False
        finally:
            blocker_release.set()
            background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
            _ = hold_job
    finally:
        engine.dispose()


# ==================== Batch P1 回归测试（F-M04 ~ F-M08, F-M11, F-M12, F-m03 ~ F-m05） ====================


def test_p1_fm04_dual_channel_error_priority_and_gatekeeper_protection():
    """F-M04: 双通道 infer_adapter_channel 对齐真实 ls_dir 优先级；502/400 不误判 PROTOCOL_DRIFT；DriveAuthRequired 映 AUTH；record_rate_limit 不降级活跃 protocol_drift。"""
    from app.extensions.adapters.aliyun_adapter import AliyunAdapter
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.adapters.drive_auth import DriveAuthRequired
    from app.extensions.adapters.pan123_adapter import Pan123Adapter
    from app.extensions.runtime.drive_op import infer_adapter_channel

    # 1) 双通道真实适配器通道识别
    c115_dual = Cloud115Adapter(
        cookie="UID=1; CID=2; SEID=3",
        config={"cookie": "UID=1; CID=2; SEID=3", "open_access_token": "tok_open"},
        no_login=True,
    )
    assert infer_adapter_channel(c115_dual) == "openapi"

    p123_dual = Pan123Adapter(
        cookie="authorization=Bearer web_tok",
        config={"open_client_id": "cid_1", "open_client_secret": "csec_1"},
        no_login=True,
    )
    assert infer_adapter_channel(p123_dual) == "openapi"

    # 缺少 open_client_secret 的不完整配置不可误判为 openapi
    p123_incomplete = Pan123Adapter(
        cookie="authorization=Bearer web_tok",
        config={"open_client_id": "cid_only"},
        no_login=True,
    )
    assert infer_adapter_channel(p123_incomplete) == "web"
    assert infer_adapter_channel(None, {"open_client_id": "cid_only"}) == "web"
    assert infer_adapter_channel(None, {"open_client_id": "cid_1", "open_client_secret": "sec_1", "cookie": "web"}) == "openapi"

    ali_dual = AliyunAdapter(config={"open_access_token": "open_tok", "refresh_token": "web_rt"}, no_login=True)
    assert infer_adapter_channel(ali_dual) == "openapi"

    # 2) 错误分类优先级
    c_502 = classify_drive_error("502 Bad Gateway: non-json response from upstream", status_code=502)
    assert c_502.kind == DriveErrorKind.TRANSIENT
    assert c_502.retryable is True

    c_400 = classify_drive_error("400 Bad Request: missing required parameter parentFileId", status_code=400)
    assert c_400.kind != DriveErrorKind.PROTOCOL_DRIFT

    c_auth_req = classify_drive_error(DriveAuthRequired(method="sms", message="需要短信验证"))
    assert c_auth_req.kind == DriveErrorKind.AUTH

    c_drift = classify_drive_error(ProtocolDriftError("502 schema_drift", drive_type="123pan"))
    assert c_drift.kind == DriveErrorKind.PROTOCOL_DRIFT

    # 3) record_rate_limit 不降级处于冷却期的 protocol_drift
    account_health_gatekeeper.reset()
    try:
        account_health_gatekeeper.record_protocol_drift("acc:p1", drive_type="123pan", channel="web", cooldown_sec=300.0, reason="missing_InfoList")
        account_health_gatekeeper.record_rate_limit("acc:p1", cooldown_sec=30.0, reason="429")
        snap = account_health_gatekeeper.snapshot()
        assert snap["acc:p1"]["state"] == "protocol_drift"
    finally:
        account_health_gatekeeper.reset()


def test_p1_fm05_fm06_fm07_fm08_risk_dir_lock_retry_queued_force_and_integrity_split(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """F-M05/F-M06/F-M07/F-M08: 115 `**` 风控不误报 PROTOCOL_DRIFT/不删<10缓存；写锁重试不重复 cliff_frozen；排队定向扫描保留 force_empty_overwrite；integrity 一等拆分 cliff_frozen。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    from app.services.lsdir_engine.pipeline import PendingDirPersist, persist_dir_batch_in_single_tx

    Session, engine = _make_file_session(tmp_path, "p1_cliff_suite.db")
    account_health_gatekeeper.reset()
    state_dir = tmp_path / "scan_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.services.drive_account_lsdir_scan.SessionLocal", Session)
    monkeypatch.setattr("app.services.lsdir_engine.pipeline.SessionLocal", Session)
    monkeypatch.setattr("app.services.drive_account_lsdir_static_state.resolve_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))
    monkeypatch.setattr("app.services.drive_account_lsdir_static_state.ensure_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))

    alerts: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "app.services.notifications.sender.send_runtime_async",
        lambda title, content, **kw: alerts.append({"title": title, "content": content}) or True,
    )

    try:
        with Session() as db:
            acc = DriveAccount(name="acc115_p1", drive_type="115", cookie="UID=1; CID=2; SEID=3", config_json="{}", enabled=True, runtime_status="active")
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)

            # 种入 5 条缓存（< 10），测试 115 `**` 风控目录绝不跌落清空这 5 条，也不误报 PROTOCOL_DRIFT
            upsert_drive_account_lsdir_items(
                db,
                account_id=acc_id,
                drive_type="115",
                parent_fid="d_small",
                parent_path="/SmallMovies",
                items=[{"fid": f"s{i}", "file_name": f"M{i}.mkv", "size": 100, "dir": False} for i in range(5)],
            )
            # 种入 12 条缓存（>= 10），测试写锁重试不重复记入 cliff_frozen_out
            upsert_drive_account_lsdir_items(
                db,
                account_id=acc_id,
                drive_type="115",
                parent_fid="d_big",
                parent_path="/BigMovies",
                items=[{"fid": f"b{i}", "file_name": f"B{i}.mkv", "size": 100, "dir": False} for i in range(12)],
            )
            db.commit()

        # 1) F-M06: 115 `**` 风控目录
        class _Risk115Adapter:
            account_name = "acc115_p1"
            config: dict[str, Any] = {}

            def get_fids(self, paths):
                return [{"file_path": p, "fid": "d_small"} for p in paths]

            def ls_dir(self, fid, max_items=0):
                return {"code": 0, "data": {"list": [{"fid": "r_star", "file_name": "**", "dir": True}]}}

        st_risk = scan_mod._refresh_account_paths(
            account_id=acc_id,
            drive_type="115",
            adapter=_Risk115Adapter(),
            target_paths=[scan_mod.TargetPathSpec(full_path="/SmallMovies", recursive=True)],
            lsdir_scope={"cache_base_path": "/SmallMovies", "lsdir_signature": f"{acc_id}:115:/SmallMovies"},
            account_name="acc115_p1",
        )
        assert st_risk.cliff_frozen_dirs == 0
        assert st_risk.failed_dirs == 1
        assert len(alerts) == 0
        assert account_health_gatekeeper.snapshot_protocol_drift() == []
        with Session() as db:
            rem_small = int(
                db.execute(
                    select(func.count()).select_from(DriveAccountLsdirCache).where(
                        DriveAccountLsdirCache.account_id == acc_id,
                        DriveAccountLsdirCache.parent_fid == "d_small",
                    )
                ).scalar()
                or 0
            )
            assert rem_small == 5

        # 2) F-M07: 写锁重试不重复追加 cliff_frozen_out
        calls = {"n": 0}
        orig_upsert = __import__("app.services.lsdir_engine.pipeline", fromlist=["upsert_drive_account_lsdir_items"]).upsert_drive_account_lsdir_items

        def _flaky_upsert(db, **kw):
            if kw.get("parent_path") == "/DirB" and calls["n"] == 0:
                calls["n"] += 1
                raise OperationalError("UPDATE", {}, Exception("database is locked"))
            return orig_upsert(db, **kw)

        monkeypatch.setattr("app.services.lsdir_engine.pipeline.upsert_drive_account_lsdir_items", _flaky_upsert)
        cliff_frozen_acc: list[Any] = []
        entries = [
            PendingDirPersist(
                parent_fid="d_big",
                parent_path="/BigMovies",
                raw_items=[],
                scanned_at=datetime.now(timezone.utc).replace(tzinfo=None),
                spec=SimpleNamespace(recursive=True),
                visited_key=("d_big", True),
            ),
            PendingDirPersist(
                parent_fid="d_b",
                parent_path="/DirB",
                raw_items=[{"fid": "fb1", "file_name": "ok.mkv", "dir": False}],
                scanned_at=datetime.now(timezone.utc).replace(tzinfo=None),
                spec=SimpleNamespace(recursive=True),
                visited_key=("d_b", True),
            ),
        ]
        scan_mod._persist_with_local_db_backoff(
            lambda: persist_dir_batch_in_single_tx(
                account_id=acc_id,
                drive_type="115",
                entries=entries,
                cliff_frozen_out=cliff_frozen_acc,
            ),
            is_paused=lambda: False,
            delays=(0.01, 0.01),
        )
        assert len(cliff_frozen_acc) == 1
        assert cliff_frozen_acc[0][0].parent_path == "/BigMovies"

        # 3) F-M05: 遇忙排队定向扫描保留并 OR 合并 force_empty_overwrite
        with scan_mod._running_accounts_lock:
            scan_mod._running_accounts.add(acc_id)
            scan_mod._pending_targeted_scans.pop(acc_id, None)
        try:
            scan_mod.trigger_drive_account_lsdir_targeted_scan(
                acc_id,
                savepath="/BigMovies",
                relative_dir_paths=None,
                source="test1",
                recursive_savepath=True,
                force_empty_overwrite=False,
            )
            scan_mod.trigger_drive_account_lsdir_targeted_scan(
                acc_id,
                savepath="/BigMovies",
                relative_dir_paths=None,
                source="test2",
                recursive_savepath=True,
                force_empty_overwrite=True,
            )
            with scan_mod._running_accounts_lock:
                queued_items = list(scan_mod._pending_targeted_scans.get(acc_id) or [])
            assert len(queued_items) == 1
            assert queued_items[0]["force_empty_overwrite"] is True
        finally:
            with scan_mod._running_accounts_lock:
                scan_mod._running_accounts.discard(acc_id)
                scan_mod._pending_targeted_scans.pop(acc_id, None)

        # 4) F-M08: _build_sync_integrity_report 一等建模 cliff_frozen_*
        rep = dl302_strm._build_sync_integrity_report(
            dry_run=False,
            candidate_total=10,
            generated_files=10,
            refresh_errors=[],
            refresh_failed_dirs=0,
            refresh_failed_dir_paths=[],
            refresh_recovered_failed_dirs=0,
            empty_cache_accounts=[],
            cliff_frozen_dirs=1,
            cliff_frozen_paths=["/BigMovies"],
        )
        assert rep["complete"] is False
        assert rep["cliff_frozen_dirs"] == 1
        assert rep["cliff_frozen_paths"] == ["/BigMovies"]
    finally:
        account_health_gatekeeper.reset()
        engine.dispose()


def test_p1_fm11_sync_rematch_tvshow_nfo_root_and_single_artwork_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F-M11 + F-m05: Show/S01 与 Specials 写 tvshow.nfo 至剧集根，多集同步重匹配剧集封面仅下载 1 次且收尾关图片 Session。"""
    from app.models.strm_scrape import StrmScrapeItem
    from app.services.media_post import nfo as nfo_service
    from app.services.strm_scrape import scraper

    Session, engine = _make_file_session(tmp_path, "p1_fm11.db")
    strm_root = tmp_path / "strm"
    for rel in (
        "115/TV/ShowA/S01/ShowA.S01E01.strm",
        "115/TV/ShowA/S01/ShowA.S01E02.strm",
        "115/TV/ShowA/Specials/ShowA.S00E01.strm",
    ):
        p = strm_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("http://127.0.0.1:5116/dl2/115/x\n", encoding="utf-8")

    artwork_dirs_called: list[Path] = []
    close_sessions_called = {"n": 0}

    monkeypatch.setattr(
        scraper,
        "get_tmdb_detail_cached",
        lambda db, *, media_type, tmdb_id: (
            True,
            {"id": tmdb_id, "name": "剧集A", "first_air_date": "2024-01-01", "poster_path": "/p.jpg"},
            False,
            False,
            True,
        ),
    )
    monkeypatch.setattr(
        nfo_service,
        "download_artwork_for_dir",
        lambda target_dir, details, **kw: artwork_dirs_called.append(Path(target_dir)) or {},
    )
    monkeypatch.setattr(
        nfo_service,
        "close_all_image_sessions",
        lambda: close_sessions_called.__setitem__("n", close_sessions_called["n"] + 1),
    )

    try:
        with Session() as db:
            rows = [
                StrmScrapeItem(rel_path="115/TV/ShowA/S01/ShowA.S01E01.strm", file_name="ShowA.S01E01.strm", dir_rel="115/TV/ShowA/S01", media_type="tv", season=1, episode=1, status="doubt"),
                StrmScrapeItem(rel_path="115/TV/ShowA/S01/ShowA.S01E02.strm", file_name="ShowA.S01E02.strm", dir_rel="115/TV/ShowA/S01", media_type="tv", season=1, episode=2, status="doubt"),
                StrmScrapeItem(rel_path="115/TV/ShowA/Specials/ShowA.S00E01.strm", file_name="ShowA.S00E01.strm", dir_rel="115/TV/ShowA/Specials", media_type="tv", season=0, episode=1, status="doubt"),
            ]
            db.add_all(rows)
            db.commit()
            for r in rows:
                db.refresh(r)

            updated, outcome = scraper.rematch_item(
                db,
                int(rows[0].id),
                media_type="tv",
                tmdb_id=424242,
                title=None,  # 测试留空 title + lock=True 时自动回填 TMDB 标题
                lock=True,
                rescrape=True,
                download_images=True,
                strm_root=str(strm_root),
                apply_to_dir=True,
            )
            assert outcome == "scraped"
            assert updated is not None and updated.title == "剧集A"
            assert (strm_root / "115" / "TV" / "ShowA" / "tvshow.nfo").is_file()
            assert not (strm_root / "115" / "TV" / "ShowA" / "S01" / "tvshow.nfo").exists()
            assert not (strm_root / "115" / "TV" / "ShowA" / "Specials" / "tvshow.nfo").exists()
            assert len(artwork_dirs_called) == 1
            assert artwork_dirs_called[0].resolve() == (strm_root / "115" / "TV" / "ShowA").resolve()
            assert close_sessions_called["n"] == 1
    finally:
        engine.dispose()


def test_p1_fm12_three_way_reconcile_route_zero_get_db_and_external_cache_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F-M12: 三方对账与导出路由不含 get_db，且二次调用命中外部 .strm 归属缓存不重复读盘。"""
    from app.api.routes import dl302_settings as dl302_routes
    from app.db.session import get_db
    from app.services import three_way_reconcile

    def _collect_dep_calls(dependant) -> set[Any]:
        calls = {dependant.call}
        for sub in getattr(dependant, "dependencies", []) or []:
            calls.update(_collect_dep_calls(sub))
        return calls

    for suffix in ("/reconcile/three-way", "/reconcile/export"):
        rt = next(r for r in dl302_routes.router.routes if getattr(r, "path", "").endswith(suffix))
        assert get_db not in _collect_dep_calls(rt.dependant), f"{suffix} 不应持 Depends(get_db)"

    Session, engine = _make_file_session(tmp_path, "p1_fm12.db")
    strm_root = tmp_path / "strm"
    ext_dir = strm_root / "openlist_ext"
    ext_dir.mkdir(parents=True, exist_ok=True)
    for i in range(8):
        (ext_dir / f"Ext{i}.strm").write_text(f"http://openlist.local:5244/d/Movies/Ext{i}.mkv\n", encoding="utf-8")

    monkeypatch.setattr(dl302_settings, "validate_strm_root_dir", lambda v: str(v))
    monkeypatch.setattr("app.core.net_safety.validate_strm_root_path", lambda p: strm_root.resolve())
    three_way_reconcile.clear_external_strm_ownership_cache()

    read_calls = {"n": 0}
    orig_owned = dl302_strm._is_owned_unmanaged_strm_file

    def _counting_owned(root, rel_posix, **kw):
        read_calls["n"] += 1
        return orig_owned(root, rel_posix, **kw)

    monkeypatch.setattr(dl302_strm, "_is_owned_unmanaged_strm_file", _counting_owned)

    try:
        with Session() as db:
            dl302_row = dl302_settings.get_or_create_dl302_setting(db)
            dl302_row.config_kv = dl302_settings.serialize_dl302_config_kv(
                {
                    "StrmEnabled": "true",
                    "StrmMode": "independent",
                    "StrmLayout": "account",
                    "StrmRootDir": str(strm_root),
                    "StrmPrefixURL": "http://127.0.0.1:5116",
                }
            )
            db.commit()

            rep1 = three_way_reconcile.build_three_way_reconcile(db, sample_limit=50)
            assert rep1["summary"]["skipped_unmanaged_external"] == 8
            assert read_calls["n"] == 8

            rep2 = three_way_reconcile.build_three_way_reconcile(db, sample_limit=50)
            assert rep2["summary"]["skipped_unmanaged_external"] == 8
            # 二次调用全部命中 (rel_path, mtime_ns, size) 缓存，零重复读盘
            assert read_calls["n"] == 8
    finally:
        three_way_reconcile.clear_external_strm_ownership_cache()
        engine.dispose()


# ==================== Batch P2 回归测试（F-m01, F-m02, F-m11, F-M15 + 私网 host 脱敏） ====================


def test_p2_fm01_diagnostic_404_before_cooldown_eviction_sample_path_next_and_private_host_scrub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """F-m01 + host 脱敏: 404/400 不扣冷却、过期冷却清理、Next 白名单保留、sample_path 失败不回退根、私网 IP host 脱敏。"""
    import time as _time
    from app.core.errors import ApiError
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.services import drive_protocol_diagnostic as dpd

    # 1) "Next" 白名单键保留
    fields = extract_whitelisted_status_fields({"code": 0, "data": {"Next": "-1", "next": "0", "secret_token": "HIDE"}})
    assert fields.get("data.Next") == "-1"
    assert fields.get("data.next") == "0"
    assert "data.secret_token" not in fields

    Session, engine = _make_file_session(tmp_path, "p2_fm01.db")
    reset_protocol_diagnostic_cooldowns()
    monkeypatch.setattr("app.services.drive_protocol_diagnostic.session_scope", lambda **_kw: Session())

    try:
        # 2) 不存在账号 404 不得占用冷却表
        with pytest.raises(ApiError) as ei_404:
            capture_drive_protocol_diagnostic_snapshot(999999)
        assert ei_404.value.http_status == 404
        assert 999999 not in dpd._DIAG_LAST_RUN_MONO

        # 3) 写入已过期冷却条目，验证下次预留冷却时自动清理
        dpd._DIAG_LAST_RUN_MONO[888888] = _time.monotonic() - (dpd._DIAG_COOLDOWN_SECONDS + 10.0)

        class _PrivateHostAdapter:
            def __init__(self, cookie="", index=0, config=None, account_name="", no_login=False):
                self.config = dict(config or {})
                self.account_name = account_name
                self._session = requests.Session()
                self._session.send = self._fake_send  # type: ignore[method-assign]

            @classmethod
            def get_config_meta(cls):
                return {
                    "drive_name": "123云盘",
                    "config_format": "json",
                    "default_config": {},
                    "config_fields": [],
                    "supports_sign_in": False,
                    "sign_in_note": "",
                }

            @classmethod
            def resolve_runtime_config(cls, config=None, cookie=""):
                return dict(config or {})

            def _fake_send(self, req, **_kw):
                class _R:
                    status_code = 200
                    headers = {"Content-Type": "application/json"}
                    text = '{"code": 0, "data": {"Next": "-1", "list": [{"fid": "f1", "file_name": "Demo.mkv", "dir": false}]}}'

                    def json(self):
                        return {
                            "code": 0,
                            "data": {"Next": "-1", "list": [{"fid": "f1", "file_name": "Demo.mkv", "dir": False}]},
                        }

                return _R()

            def init(self) -> bool:
                return True

            def get_fids(self, paths):
                return []  # 模拟路径不存在

            def ls_dir(self, fid: str, max_items: int = 5):
                req = requests.Request("GET", "http://192.168.10.22:8080/b/api/file/list/new?limit=5").prepare()
                resp = self._session.send(req)
                return resp.json()

            def get_download_url_by_fid(self, file_id: str, user_agent: str = "", **_kw):
                return "http://127.0.0.1:9999/download/Demo.mkv?token=SECRET"

        with Session() as db:
            acc1 = DriveAccount(name="Pan123BadSample", drive_type="123pan", cookie="c=1", enabled=True, runtime_status="active")
            acc2 = DriveAccount(name="Pan123PrivHost", drive_type="123pan", cookie="c=2", enabled=True, runtime_status="active")
            db.add_all([acc1, acc2])
            db.commit()
            acc1_id, acc2_id = int(acc1.id), int(acc2.id)

        monkeypatch.setitem(AdapterFactory.ADAPTER_MAP, "123pan", _PrivateHostAdapter)

        # 4) sample_path 无法解析时显式失败，严禁静默回退根目录伪绿
        snap_bad = capture_drive_protocol_diagnostic_snapshot(acc1_id, sample_path="/不存在的路径")
        assert 888888 not in dpd._DIAG_LAST_RUN_MONO
        assert snap_bad["steps"]["ls_dir"]["attempted"] is True
        assert snap_bad["steps"]["ls_dir"]["ok"] is False
        assert "sample_path_not_found" in str(snap_bad["steps"]["ls_dir"]["error"] or "")
        assert snap_bad["diagnosis"]["status"] != "ok"

        # 5) 正常路径下，内网/回环代理 host 与 download url_host 均脱敏为 <private_ip>
        snap_ok = capture_drive_protocol_diagnostic_snapshot(acc2_id, include_download_probe=True)
        assert snap_ok["diagnosis"]["status"] == "ok"
        assert snap_ok["steps"]["ls_dir"]["listing_status_fields"].get("data.Next") == "-1"
        assert snap_ok["http_traces"][0]["request"]["host"] == "<private_ip>"
        assert snap_ok["steps"]["download"]["ok"] is True
        assert snap_ok["steps"]["download"]["url_host"] == "<private_ip>"
        dumped = json.dumps(snap_ok, ensure_ascii=False)
        assert "192.168.10.22" not in dumped
        assert "127.0.0.1" not in dumped
    finally:
        reset_protocol_diagnostic_cooldowns()
        engine.dispose()


def test_p2_fm02_fm11_audit_label_and_strm_scrape_query_max_length():
    """F-m02 + F-m11: 审计标签登记完整，GET /api/strm-scrape/items 查询参数均受 max_length 约束。"""
    from app.api.routes import strm_scrape as strm_scrape_route
    from app.services import audit

    assert audit.category_of("drive_account.protocol_diagnostic") == "drive_account"
    assert audit.action_label("drive_account.protocol_diagnostic") == "导出网盘协议诊断快照"

    items_route = next(
        r for r in strm_scrape_route.router.routes if getattr(r, "path", "") == "/items" and "GET" in (getattr(r, "methods", set()) or set())
    )
    query_params = {p.name: p for p in items_route.dependant.query_params}
    expected_caps = {"status": 64, "media_type": 32, "dir_prefix": 512, "q": 200}
    for pname, expected_max in expected_caps.items():
        assert pname in query_params
        meta = getattr(query_params[pname].field_info, "metadata", []) or []
        max_lens = [getattr(m, "max_length", None) for m in meta if getattr(m, "max_length", None) is not None]
        assert expected_max in max_lens, f"{pname} missing max_length={expected_max} (got {max_lens})"


def test_p2_fm15_openlist_sentinel_workflow_hardening():
    """F-M15: OpenList 哨兵 workflow 收紧权限/超时/并发，且内嵌脚本可合法编译并具备全失败非零退出与防注入护栏。"""
    wf_path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "openlist-driver-sentinel.yml"
    raw = wf_path.read_text(encoding="utf-8")
    assert "permissions: {}" in raw
    assert "timeout-minutes: 10" in raw
    assert "concurrency:" in raw
    assert "failed_drivers" in raw
    assert "sys.exit(1)" in raw
    assert 'startswith("https://")' in raw
    assert "_ALLOWED_COMMIT_PREFIX" in raw

    # 提取 heredoc 里的 Python 脚本验证语法可编译
    marker = "python3 - <<'PY'\n"
    start = raw.index(marker) + len(marker)
    end = raw.rindex("\n          PY")
    script_lines = [line[10:] if line.startswith("          ") else line for line in raw[start:end].splitlines()]
    compile("\n".join(script_lines), str(wf_path), "exec")


def test_strm_health_skips_trash_hidden_dirs_and_external_strm(tmp_path: Path):
    """坏链检查必须自动跳过 .trash/、_artifacts-backup/、隐藏目录及非本系统 /dl2/ 外部工具 .strm。"""
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import strm_health

    Session, engine = _make_file_session(tmp_path, "strm_health_trash.db")
    strm_root = tmp_path / "strm"
    (strm_root / ".trash" / "20261207-041703" / "115").mkdir(parents=True, exist_ok=True)
    (strm_root / ".trash" / "20261207-041703" / "115" / "Deleted.S01E01.strm").write_text(
        "http://127.0.0.1:5116/dl2/115/Deleted.S01E01.mkv\n", encoding="utf-8"
    )
    (strm_root / "_artifacts-backup").mkdir(parents=True, exist_ok=True)
    (strm_root / "_artifacts-backup" / "Old.strm").write_text(
        "http://127.0.0.1:5116/dl2/115/Old.mkv\n", encoding="utf-8"
    )
    (strm_root / ".hidden").mkdir(parents=True, exist_ok=True)
    (strm_root / ".hidden" / "Hidden.strm").write_text("", encoding="utf-8")
    (strm_root / "115").mkdir(parents=True, exist_ok=True)
    (strm_root / "115" / "Alive.mkv.strm").write_text(
        "http://127.0.0.1:5116/dl2/115/Alive.mkv\n", encoding="utf-8"
    )
    (strm_root / "115" / "MissingInCache.strm").write_text(
        "http://127.0.0.1:5116/dl2/115/Gone.mkv\n", encoding="utf-8"
    )
    (strm_root / "openlist").mkdir(parents=True, exist_ok=True)
    (strm_root / "openlist" / "External.strm").write_text(
        "http://192.168.1.2:5244/d/Movies/External.mkv\n", encoding="utf-8"
    )

    try:
        with Session() as db:
            acc = DriveAccount(name="H115", drive_type="115", cookie="UID=1", enabled=True, runtime_status="active")
            db.add(acc)
            db.flush()
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    fid="f1",
                    parent_fid="0",
                    name="Alive.mkv",
                    full_path="/Alive.mkv",
                    is_dir=False,
                    size=1024,
                )
            )
            db.commit()

            res = strm_health.run_strm_health_check(db, strm_root=strm_root, probe_http=False, auto_heal=False)
            # 仅统计 115/Alive.mkv.strm、115/MissingInCache.strm、openlist/External.strm 共 3 条；.trash/_artifacts-backup/.hidden 全部跳过
            assert res["checked"] == 3
            assert res["skipped_external"] == 1
            assert res["healthy"] == 2
            assert res["broken"] == 1
            assert [b["rel_path"] for b in res["broken_items"]] == ["115/MissingInCache.strm"]
            assert "lsdir" not in res["broken_items"][0]["reason"]
    finally:
        engine.dispose()


def test_identify_colon_subtitle_alias_verification_and_season_pack_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """TMDB 识别 3 项增强：冒号副标题降级检索、异语候选别名表核验、季包压制组目录继承父目录中文名。"""
    from app.services.monitor_organize import identify

    # 1) 季包压制组目录清洗 H.265-HiveWeb 且继承父目录中文名 `斗破苍穹`
    parent_rel = "115/电视剧/国漫/斗破苍穹 (2017)/Fights.Break.Sphere.S01.2160p.WEB-DL.AAC.H.265-HiveWeb"
    assert identify.parse_dir_title("Fights.Break.Sphere.S01.2160p.WEB-DL.AAC.H.265-HiveWeb") == "Fights Break Sphere"
    assert identify.work_title_from_parent(parent_rel) == "斗破苍穹"
    # 直接放在分类目录下的季包（无外层作品目录）仍安全回退到洗净后的英文名
    assert identify.work_title_from_parent("115/电视剧/国漫/Fights.Break.Sphere.S01.2160p.WEB-DL.AAC.H.265-HiveWeb") == "Fights Break Sphere"
    parsed_btth = identify.parse_media_name(
        "Fights.Break.Sphere.S01E01.2160p.WEB-DL.AAC.H.265-HiveWeb.strm",
        parent_dir=parent_rel,
        directory_title=identify.work_title_from_parent(parent_rel),
    )
    assert parsed_btth.title == "斗破苍穹"
    assert parsed_btth.alt_title == "Fights Break Sphere"
    assert parsed_btth.season == 1 and parsed_btth.episode == 1

    # 2) 冒号副标题扩展查询词
    q_jw = identify._expand_bilingual_queries("侏罗纪世界3：统治霸权", "")
    assert "侏罗纪世界3：统治霸权" in q_jw
    assert "侏罗纪世界3" in q_jw
    assert "统治霸权" in q_jw

    # 3) 端到端验证：冒号副标题命中 + 异语英文候选经 alternative_titles/translations 核验通过
    Session, engine = _make_file_session(tmp_path, "identify_tmdb_3fix.db")
    try:
        def _fake_tmdb_search(db, *, q: str, search_type: str = "multi", year=None, **_kw):
            if q == "侏罗纪世界3":
                return True, [{"id": 507086, "media_type": "movie", "title": "侏罗纪世界3", "release_date": "2022-06-01"}], 1, 1, 1
            if q in ("暗夜博士：莫比亚斯", "暗夜博士", "莫比亚斯"):
                return True, [{"id": 526896, "media_type": "movie", "title": "Morbius", "original_title": "Morbius", "release_date": "2022-03-30"}], 1, 1, 1
            return True, [], 1, 1, 0

        def _fake_fetch_details_with_aliases(db, *, media_type: str, tmdb_id: int):
            if tmdb_id == 526896:
                return {
                    "id": 526896,
                    "title": "Morbius",
                    "release_date": "2022-03-30",
                    "alternative_titles": {"titles": [{"iso_3166_1": "CN", "title": "暗夜博士：莫比亚斯"}]},
                    "translations": {"translations": [{"iso_3166_1": "CN", "data": {"title": "莫比亚斯"}}]},
                }
            if tmdb_id == 507086:
                return {"id": 507086, "title": "侏罗纪世界3", "release_date": "2022-06-01"}
            return None

        monkeypatch.setattr(identify, "tmdb_search", _fake_tmdb_search)
        monkeypatch.setattr(identify, "_fetch_details", _fake_fetch_details_with_aliases)
        monkeypatch.setattr(identify, "_fetch_details_with_aliases", _fake_fetch_details_with_aliases)

        with Session() as db:
            r_jw = identify.identify_file(
                db,
                file_name="侏罗纪世界3：统治霸权 (2022) - 2160p.strm",
                parent_dir="115/电影/外语电影/侏罗纪世界3：统治霸权 (2022)",
                directory_title="侏罗纪世界3：统治霸权",
                media_type_hint="movie",
                use_tmdb=True,
                ai_enabled=False,
            )
            assert r_jw.stage == "tmdb"
            assert r_jw.tmdb_id == "507086"

            r_morb = identify.identify_file(
                db,
                file_name="暗夜博士：莫比亚斯 (2022) - 2160p.strm",
                parent_dir="115/电影/外语电影/暗夜博士：莫比亚斯 (2022)",
                directory_title="暗夜博士：莫比亚斯",
                media_type_hint="movie",
                use_tmdb=True,
                ai_enabled=False,
            )
            assert r_morb.stage == "tmdb"
            assert r_morb.tmdb_id == "526896"
    finally:
        engine.dispose()


def test_v2581_stale_404_explicit_tmdb_id_falls_back_to_search(tmp_path: Path, monkeypatch) -> None:
    """v2.58.1: 显式 [tmdb=1365159] 在 TMDB 已配置且明确 404 时自动回退片名+年份搜索；未配置 TMDB 时保留显式 ID。"""
    from app.services.monitor_organize import identify

    Session, engine = _make_file_session(tmp_path, "stale_404_identify.db")
    try:
        def _fake_detail_configured(db, *, media_type: str, tmdb_id: int, **_kw):
            if int(tmdb_id) == 1365159:
                return True, None, None, None, None  # 明确 404
            if int(tmdb_id) == 1860290 and media_type == "movie":
                return True, {"id": 1860290, "title": "无间道 (正序版)", "release_date": "2006-01-01"}, None, None, None
            return True, None, None, None, None

        def _fake_search(db, *, q: str, search_type: str = "multi", year=None, **_kw):
            if "无间道正序版" in q:
                return (
                    True,
                    [{"id": 1860290, "media_type": "movie", "title": "无间道 (正序版)", "release_date": "2006-01-01"}],
                    1,
                    1,
                    1,
                )
            return True, [], 1, 1, 0

        monkeypatch.setattr(identify, "get_tmdb_detail_cached", _fake_detail_configured)
        monkeypatch.setattr(identify, "tmdb_search", _fake_search)

        with Session() as db:
            res = identify.identify_file(
                db,
                file_name="无间道正序版.2006.2160p.DV.HDR.BluRay.H265.6Audios.strm",
                parent_dir="115/电影/外语电影/W-无间道正序版-2006-[tmdb=1365159]",
                directory_title=identify.work_title_from_parent("115/电影/外语电影/W-无间道正序版-2006-[tmdb=1365159]"),
                media_type_hint="movie",
                use_tmdb=True,
                ai_enabled=False,
            )
            assert res.stage == "tmdb"
            assert res.tmdb_id == "1860290"
            assert "无效或已删除" in (res.reason or "")

            # TMDB 未配置时：不丢弃显式 ID
            monkeypatch.setattr(
                identify,
                "get_tmdb_detail_cached",
                lambda db, *, media_type, tmdb_id, **_kw: (False, None, None, None, None),
            )
            res_unconf = identify.identify_file(
                db,
                file_name="无间道正序版.2006.2160p.strm",
                parent_dir="115/电影/外语电影/W-无间道正序版-2006-[tmdb=1365159]",
                media_type_hint="movie",
                use_tmdb=True,
                ai_enabled=False,
            )
            assert res_unconf.tmdb_id == "1365159"
    finally:
        engine.dispose()


def test_v2581_batch_and_single_scrape_stale_404_recovery_and_lock_protection(
    tmp_path: Path, monkeypatch
) -> None:
    """v2.58.1: 批量与单条刮削遇已删除 404 TMDB ID 时，未锁定条目按组仅重搜 1 次并覆盖旧 NFO；已锁定条目绝不被覆盖。"""
    import threading

    from app.models.strm_scrape import StrmScrapeItem
    from app.services.monitor_organize import identify
    from app.services.strm_scrape import batch_engine, scraper

    Session, engine = _make_file_session(tmp_path, "stale_404_scrape.db")
    try:
        strm_root = tmp_path / "strm"
        show_dir = strm_root / "115" / "电视剧" / "日番" / "关于邻家的天使大人 (2023)"
        s1_dir = show_dir / "Season 01"
        s1_dir.mkdir(parents=True, exist_ok=True)
        ep1 = s1_dir / "关于邻家的天使大人 S01E01.strm"
        ep2 = s1_dir / "关于邻家的天使大人 S01E02.strm"
        ep1.write_text("http://example.local/dl2/1", encoding="utf-8")
        ep2.write_text("http://example.local/dl2/2", encoding="utf-8")
        # 放一份带旧失效 ID 的 tvshow.nfo，验证恢复后会被覆盖更新
        (show_dir / "tvshow.nfo").write_text("<tvshow><tmdbid>2106489</tmdbid></tvshow>", encoding="utf-8")

        mov_dir = strm_root / "115" / "电影" / "W-无间道正序版-2006-[tmdb=1365159]"
        mov_dir.mkdir(parents=True, exist_ok=True)
        mov_strm = mov_dir / "无间道正序版.2006.strm"
        mov_strm.write_text("http://example.local/dl2/3", encoding="utf-8")

        identify_calls = {"count": 0}

        def _fake_detail_fn(db, *, media_type: str, tmdb_id: int, **_kw):
            tid = int(tmdb_id)
            if tid in (2106489, 1365159, 9999999):
                return True, None, None, None, None
            if tid == 154743 and media_type == "tv":
                return True, {"id": 154743, "name": "邻家的天使同学", "first_air_date": "2023-01-07", "genres": []}, None, None, None
            if tid == 1860290 and media_type == "movie":
                return True, {"id": 1860290, "title": "无间道 (正序版)", "release_date": "2006-01-01", "genres": []}, None, None, None
            return True, None, None, None, None

        orig_identify_file = identify.identify_file

        def _counting_identify(*args, **kwargs):
            identify_calls["count"] += 1
            return orig_identify_file(*args, **kwargs)

        def _fake_search(db, *, q: str, search_type: str = "multi", year=None, **_kw):
            if "邻家的天使" in q:
                return True, [{"id": 154743, "media_type": "tv", "name": "邻家的天使同学", "first_air_date": "2023-01-07"}], 1, 1, 1
            if "无间道正序版" in q:
                return True, [{"id": 1860290, "media_type": "movie", "title": "无间道 (正序版)", "release_date": "2006-01-01"}], 1, 1, 1
            return True, [], 1, 1, 0

        monkeypatch.setattr(identify, "identify_file", _counting_identify)
        monkeypatch.setattr(identify, "get_tmdb_detail_cached", _fake_detail_fn)
        monkeypatch.setattr(identify, "tmdb_search", _fake_search)
        monkeypatch.setattr(scraper, "get_tmdb_detail_cached", _fake_detail_fn)

        # 1) batch_engine：2 集未锁定 + 1 条已锁定
        snaps_unlocked = [
            batch_engine.ScrapeItemSnap(
                id=1,
                rel_path="115/电视剧/日番/关于邻家的天使大人 (2023)/Season 01/关于邻家的天使大人 S01E01.strm",
                file_name="关于邻家的天使大人 S01E01.strm",
                dir_rel="115/电视剧/日番/关于邻家的天使大人 (2023)/Season 01",
                media_type="tv",
                title="关于邻家的天使大人",
                year=2023,
                season=1,
                episode=1,
                tmdb_id=2106489,
                poster_path=None,
                status="failed",
                locked=False,
                has_nfo=False,
                has_poster=False,
            ),
            batch_engine.ScrapeItemSnap(
                id=2,
                rel_path="115/电视剧/日番/关于邻家的天使大人 (2023)/Season 01/关于邻家的天使大人 S01E02.strm",
                file_name="关于邻家的天使大人 S01E02.strm",
                dir_rel="115/电视剧/日番/关于邻家的天使大人 (2023)/Season 01",
                media_type="tv",
                title="关于邻家的天使大人",
                year=2023,
                season=1,
                episode=2,
                tmdb_id=2106489,
                poster_path=None,
                status="failed",
                locked=False,
                has_nfo=False,
                has_poster=False,
            ),
        ]
        group = batch_engine.WorkGroup(
            key="tv:115/电视剧/日番/关于邻家的天使大人 (2023)",
            kind="tv",
            show_dir_rel="115/电视剧/日番/关于邻家的天使大人 (2023)",
            items=snaps_unlocked,
        )
        res_batch = batch_engine.process_work_group(
            group,
            session_factory=Session,
            caller_db=None,
            root=strm_root,
            mode="missing_only",
            download_images=False,
            download_episode_thumbs=False,
            global_words=[],
            sibling_tmdb_by_dir={},
            detail_mem_cache={},
            tvshow_written_dirs=set(),
            artwork_done_dirs=set(),
            shared_lock=threading.Lock(),
            pacer=batch_engine.AdaptiveTmdbPacer(qps=12.0),
            stop_event=threading.Event(),
            get_detail_fn=_fake_detail_fn,
            check_nfo_poster_fn=lambda root, rel, mt: (True, False),
        )
        assert len(res_batch["outcomes"]) == 2
        assert all(o.outcome == "scraped" and o.tmdb_id == 154743 for o in res_batch["outcomes"])
        assert identify_calls["count"] == 1  # 同剧 2 集仅按片名重搜 1 次
        assert "<tmdbid>154743</tmdbid>" in (show_dir / "tvshow.nfo").read_text(encoding="utf-8")

        # 已锁定条目绝不覆盖
        snap_locked = batch_engine.ScrapeItemSnap(
            id=3,
            rel_path="115/电视剧/日番/关于邻家的天使大人 (2023)/Season 01/关于邻家的天使大人 S01E01.strm",
            file_name="关于邻家的天使大人 S01E01.strm",
            dir_rel="115/电视剧/日番/关于邻家的天使大人 (2023)/Season 01",
            media_type="tv",
            title="关于邻家的天使大人",
            year=2023,
            season=1,
            episode=1,
            tmdb_id=2106489,
            poster_path=None,
            status="failed",
            locked=True,
            has_nfo=False,
            has_poster=False,
        )
        res_locked = batch_engine.process_work_group(
            batch_engine.WorkGroup(key="tv:locked", kind="tv", show_dir_rel="115/电视剧/日番/关于邻家的天使大人 (2023)", items=[snap_locked]),
            session_factory=Session,
            caller_db=None,
            root=strm_root,
            mode="overwrite",
            download_images=False,
            download_episode_thumbs=False,
            global_words=[],
            sibling_tmdb_by_dir={},
            detail_mem_cache={},
            tvshow_written_dirs=set(),
            artwork_done_dirs=set(),
            shared_lock=threading.Lock(),
            pacer=batch_engine.AdaptiveTmdbPacer(qps=12.0),
            stop_event=threading.Event(),
            get_detail_fn=_fake_detail_fn,
            check_nfo_poster_fn=lambda root, rel, mt: (False, False),
        )
        assert res_locked["outcomes"][0].status == "failed"
        assert res_locked["outcomes"][0].tmdb_id == 2106489
        assert "已锁定的 TMDB ID #2106489" in (res_locked["outcomes"][0].error or "")

        # 2) 单条 _scrape_single：自动恢复 + 无法恢复时转 doubt 清空死 ID
        with Session() as db:
            row_ok = StrmScrapeItem(
                rel_path="115/电影/W-无间道正序版-2006-[tmdb=1365159]/无间道正序版.2006.strm",
                file_name="无间道正序版.2006.strm",
                dir_rel="115/电影/W-无间道正序版-2006-[tmdb=1365159]",
                media_type="movie",
                title="无间道正序版",
                year=2006,
                tmdb_id=1365159,
                status="failed",
                locked=False,
            )
            row_miss = StrmScrapeItem(
                rel_path="115/电影/不存在片名/不存在片名.2099.strm",
                file_name="不存在片名.2099.strm",
                dir_rel="115/电影/不存在片名",
                media_type="movie",
                title="不存在片名",
                year=2099,
                tmdb_id=9999999,
                status="failed",
                locked=False,
            )
            db.add_all([row_ok, row_miss])
            db.commit()

            st1 = scraper._scrape_single(db, row_ok, strm_root, mode="missing_only", download_images=False)
            assert st1 == "scraped"
            assert row_ok.tmdb_id == 1860290
            assert "<tmdbid>1860290</tmdbid>" in (mov_dir / "movie.nfo").read_text(encoding="utf-8")

            st2 = scraper._scrape_single(db, row_miss, strm_root, mode="missing_only", download_images=False)
            assert st2 == "failed"
            assert row_miss.status == "doubt"
            assert row_miss.tmdb_id is None
            assert "原 TMDB ID #9999999" in (row_miss.error or "")
    finally:
        engine.dispose()


def test_v2581_batch_lock_endpoint_and_guardrails(tmp_path: Path) -> None:
    """v2.58.1: 批量锁定/解锁仅更新显式勾选的 item_ids，拒绝空列表/非法 ID，且审计标签已注册。"""
    from types import SimpleNamespace
    import pytest
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.api.routes.strm_scrape import post_batch_lock_items
    from app.core.errors import ApiError
    from app.models.audit_log import AuditLog
    from app.models.strm_scrape import StrmScrapeItem
    from app.schemas.strm_scrape import StrmScrapeBatchLockIn
    from app.services import audit

    assert "strm_scrape.items.batch_lock" in audit.AUDIT_ACTIONS

    # 空列表必须被 Schema 拒绝（严禁退化全表更新）
    with pytest.raises(ValidationError):
        StrmScrapeBatchLockIn(item_ids=[], locked=True)

    Session, engine = _make_file_session(tmp_path, "batch_lock.db")
    try:
        fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"user-agent": "pytest"})
        fake_user = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))
        with Session() as db:
            r1 = StrmScrapeItem(rel_path="a/1.strm", file_name="1.strm", dir_rel="a", status="scraped", locked=False)
            r2 = StrmScrapeItem(rel_path="a/2.strm", file_name="2.strm", dir_rel="a", status="scraped", locked=False)
            r3 = StrmScrapeItem(rel_path="a/3.strm", file_name="3.strm", dir_rel="a", status="scraped", locked=False)
            db.add_all([r1, r2, r3])
            db.commit()
            id1, id2, id3 = r1.id, r2.id, r3.id

            # 非正整数 ID 必须报 400
            with pytest.raises(ApiError) as exc_info:
                post_batch_lock_items(fake_req, StrmScrapeBatchLockIn(item_ids=[0, -5], locked=True), fake_user, db)
            assert exc_info.value.http_status == 400
            assert exc_info.value.code == "STRM_SCRAPE_INVALID_IDS"

            # 仅锁定 id1, id2，不动 id3
            out_lock = post_batch_lock_items(fake_req, StrmScrapeBatchLockIn(item_ids=[id1, id2, id1], locked=True), fake_user, db)
            assert out_lock.ok is True
            assert out_lock.updated == 2
            assert out_lock.locked is True
            assert db.get(StrmScrapeItem, id1).locked is True
            assert db.get(StrmScrapeItem, id2).locked is True
            assert db.get(StrmScrapeItem, id3).locked is False

            # 仅解锁 id1，保留 id2 锁定
            out_unlock = post_batch_lock_items(fake_req, StrmScrapeBatchLockIn(item_ids=[id1], locked=False), fake_user, db)
            assert out_unlock.updated == 1
            assert out_unlock.locked is False
            assert db.get(StrmScrapeItem, id1).locked is False
            assert db.get(StrmScrapeItem, id2).locked is True
            assert db.get(StrmScrapeItem, id3).locked is False

            logs = db.query(AuditLog).filter(AuditLog.action == "strm_scrape.items.batch_lock").all()
            assert len(logs) == 2
    finally:
        engine.dispose()


def test_v2582_ai_preview_readonly_and_apply_with_source_tags(tmp_path: Path, monkeypatch) -> None:
    """v2.58.2: AI 兜底预览严格只读且按作品聚合（支持双语 search_queries 核验）；同意应用后持久化 ai_hit/ai_miss 并可筛选。"""
    from app.models.strm_scrape import StrmScrapeItem
    from app.schemas.strm_scrape import StrmScrapeItemOut
    from app.services.monitor_organize import ai_provider, identify
    from app.services.strm_scrape import ai_assist, scraper

    Session, engine = _make_file_session(tmp_path, "ai_preview_apply.db")
    try:
        strm_root = tmp_path / "strm"
        s1_dir = strm_root / "115" / "综艺" / "厚毁" / "油期-"
        s1_dir.mkdir(parents=True, exist_ok=True)
        (s1_dir / "EP01.strm").write_text("http://example.local/dl2/1", encoding="utf-8")
        (s1_dir / "EP02.strm").write_text("http://example.local/dl2/2", encoding="utf-8")

        with Session() as db:
            i1 = StrmScrapeItem(
                rel_path="115/综艺/厚毁/油期-/EP01.strm",
                file_name="EP01.strm",
                dir_rel="115/综艺/厚毁/油期-",
                media_type="tv",
                title="油期",
                season=1,
                episode=1,
                tmdb_id=None,
                status="doubt",
                locked=False,
            )
            i2 = StrmScrapeItem(
                rel_path="115/综艺/厚毁/油期-/EP02.strm",
                file_name="EP02.strm",
                dir_rel="115/综艺/厚毁/油期-",
                media_type="tv",
                title="油期",
                season=1,
                episode=2,
                tmdb_id=None,
                status="doubt",
                locked=False,
            )
            i_miss = StrmScrapeItem(
                rel_path="115/电影/神秘乱码片/xyz999.strm",
                file_name="xyz999.strm",
                dir_rel="115/电影/神秘乱码片",
                media_type="movie",
                title="xyz999",
                tmdb_id=None,
                status="doubt",
                locked=False,
            )
            i_scraped = StrmScrapeItem(
                rel_path="115/电影/老电影/老电影.strm",
                file_name="老电影.strm",
                dir_rel="115/电影/老电影",
                media_type="movie",
                title="老电影",
                tmdb_id=55555,
                status="scraped",
                has_nfo=True,
                locked=False,
            )
            db.add_all([i1, i2, i_miss, i_scraped])
            db.commit()
            id1, id2, id_miss, id_scraped = i1.id, i2.id, i_miss.id, i_scraped.id

        # 1) 未配置 AI 时友好返回 ai_configured=False
        monkeypatch.setattr(ai_provider, "load_ai_config", lambda db=None: ai_provider.AIConfig(enabled=False))
        res_unconf = ai_assist.preview_ai_fallback(session_factory=Session)
        assert res_unconf["ai_configured"] is False
        assert res_unconf["total_works"] == 0

        # 2) 配置 AI 后预览：同剧 2 集仅调用 1 次 AI，且支持 search_queries 二次检索核验
        ai_calls = {"count": 0}
        monkeypatch.setattr(
            ai_provider,
            "load_ai_config",
            lambda db=None: ai_provider.AIConfig(
                enabled=True, base_url="https://ai.example/v1", model="deepseek-v4.1-flash", api_key="sk-test"
            ),
        )

        def _fake_ai_identify(**kw):
            ai_calls["count"] += 1
            if "厚毁" in str(kw.get("parent_dir") or ""):
                return {
                    "kind": "show",
                    "media_type": "tv",
                    "is_pack": False,
                    "is_variety": True,
                    "tmdb_id": None,
                    "season": 1,
                    "episode": 1,
                    "confidence": 0.91,
                    "title": "后会友期",
                    "search_queries": ["后会友期", "See You Again Friends"],
                    "year": 2024,
                    "reason": "中文谐音反推：厚毁油期 → 后会友期",
                }
            return None

        def _fake_search(db, *, q: str, search_type: str = "multi", year=None, **_kw):
            if q in ("后会友期", "See You Again Friends"):
                return True, [{"id": 270001, "media_type": "tv", "name": "后会友期", "first_air_date": "2024-08-01"}], 1, 1, 1
            return True, [], 1, 1, 0

        def _fake_detail(db, *, media_type: str, tmdb_id: int, **_kw):
            if int(tmdb_id) == 270001 and media_type == "tv":
                return True, {"id": 270001, "name": "后会友期", "first_air_date": "2024-08-01", "genres": []}, None, None, None
            return True, None, None, None, None

        monkeypatch.setattr(ai_provider, "identify_with_ai", _fake_ai_identify)
        monkeypatch.setattr(identify, "tmdb_search", _fake_search)
        monkeypatch.setattr(identify, "get_tmdb_detail_cached", _fake_detail)
        monkeypatch.setattr(ai_assist, "get_tmdb_detail_cached", _fake_detail)
        monkeypatch.setattr(scraper, "get_tmdb_detail_cached", _fake_detail)

        # 空 item_ids 必须 Fail-Closed 返回 0 部
        res_empty = ai_assist.preview_ai_fallback(session_factory=Session, item_ids=[])
        assert res_empty["total_works"] == 0

        res_prev = ai_assist.preview_ai_fallback(session_factory=Session, max_works=10)
        assert res_prev["ai_configured"] is True
        assert res_prev["total_works"] == 2
        assert res_prev["ai_hit_works"] == 1
        assert res_prev["unmatched_works"] == 1
        assert ai_calls["count"] == 2  # 2 部作品（含 2 集综艺）仅调用 2 次 AI

        hit_work = next(w for w in res_prev["items"] if w["ai_status"] == "ai_hit")
        miss_work = next(w for w in res_prev["items"] if w["ai_status"] == "ai_miss")
        assert sorted(hit_work["item_ids"]) == sorted([id1, id2])
        assert hit_work["tmdb_id"] == 270001
        assert hit_work["verified"] is True and hit_work["default_approved"] is True
        assert miss_work["verified"] is False and miss_work["default_approved"] is False

        # 确认预览纯只读：数据库未做任何修改
        with Session() as db:
            assert db.get(StrmScrapeItem, id1).tmdb_id is None
            assert db.get(StrmScrapeItem, id1).locked is False

            # 3) 用户同意 hit_work 并标记 miss_work（start_scrape=False 避免起后台线程）
            applied = ai_assist.apply_ai_fallback_approvals(
                db,
                approvals=[
                    {
                        "item_ids": hit_work["item_ids"],
                        "media_type": "tv",
                        "tmdb_id": 270001,
                        "title": "后会友期",
                        "year": 2024,
                        "lock": True,
                        "source": "ai_hit",
                        "reason": hit_work["reason"],
                    }
                ],
                missed_item_ids=miss_work["item_ids"],
                start_scrape=False,
            )
            db.commit()
            assert applied["applied_works"] == 1
            assert applied["applied_items"] == 2
            assert applied["marked_missed"] == 1

            # 单条落盘 NFO 后仍完整保留 ai_hit 来源标签
            row1 = db.get(StrmScrapeItem, id1)
            assert row1.tmdb_id == 270001 and row1.locked is True
            st = scraper._scrape_single(db, row1, strm_root, mode="overwrite", download_images=False)
            assert st == "scraped"
            db.commit()
            assert StrmScrapeItemOut.model_validate(row1).identify_source == "ai_hit"

            # 校验列表筛选：ai（ai_hit + ai_miss）、ai_hit、ai_miss、tmdb、summary.ai_fallback
            list_ai = scraper.list_items(db, identify_source="ai")
            assert list_ai["total"] == 3
            assert list_ai["summary"]["ai_fallback"] == 3
            assert scraper.list_items(db, identify_source="ai_hit")["total"] == 2
            assert scraper.list_items(db, identify_source="ai_miss")["total"] == 1
            assert scraper.list_items(db, identify_source="tmdb")["total"] == 1
            # 未同意的 miss 条目 status/tmdb_id 未被破坏
            assert db.get(StrmScrapeItem, id_miss).status == "doubt"
            assert db.get(StrmScrapeItem, id_miss).tmdb_id is None
            assert db.get(StrmScrapeItem, id_scraped).tmdb_id == 55555
    finally:
        engine.dispose()


def test_v2582_organize_records_identify_source_and_ai_filter(tmp_path: Path) -> None:
    """v2.58.2: 整理记录统一输出 identify_source（rule/tmdb/ai_hit/ai_miss/manual）并支持仅看 AI 兜底筛选。"""
    from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
    from app.models.monitor_organize_task import MonitorOrganizeTask
    from app.models.monitor_source import MonitorSource
    from app.services import organize_records

    Session, engine = _make_file_session(tmp_path, "org_records_ai_src.db")
    try:
        with Session() as db:
            src = MonitorSource(name="测试源", account_name="115", dir_path="/待整理")
            db.add(src)
            db.flush()
            task = MonitorOrganizeTask(name="测试任务", source_id=src.id, target_root="/媒体库")
            db.add(task)
            db.flush()
            run = MonitorOrganizeRun(task_id=task.id, source_id=src.id, status="success", mode="apply")
            db.add(run)
            db.flush()
            db.add_all(
                [
                    MonitorOrganizePlanItem(
                        run_id=run.id,
                        fid="f1",
                        origin_name="厚毁油期.EP01.mkv",
                        origin_path="/待整理/厚毁油期.EP01.mkv",
                        status="applied",
                        media_type="tv",
                        title="后会友期",
                        tmdb_id=270001,
                        identify_stage="ai",
                        reason="AI 命中 后会友期 置信度0.92",
                    ),
                    MonitorOrganizePlanItem(
                        run_id=run.id,
                        fid="f2",
                        origin_name="乱码.mkv",
                        origin_path="/待整理/乱码.mkv",
                        status="needs_confirm",
                        media_type="movie",
                        title="乱码",
                        identify_stage="rule",
                        reason="TMDB 候选置信度不足(0.20)；AI 未给出可信结果",
                    ),
                    MonitorOrganizePlanItem(
                        run_id=run.id,
                        fid="f3",
                        origin_name="正常电影.2024.mkv",
                        origin_path="/待整理/正常电影.2024.mkv",
                        status="applied",
                        media_type="movie",
                        title="正常电影",
                        tmdb_id=1001,
                        identify_stage="tmdb",
                        reason="TMDB 命中",
                    ),
                    MonitorOrganizePlanItem(
                        run_id=run.id,
                        fid="f4",
                        origin_name="手动锁定.mkv",
                        origin_path="/待整理/手动锁定.mkv",
                        status="applied",
                        media_type="movie",
                        title="手动锁定",
                        tmdb_id=1002,
                        identify_stage="tmdb",
                        is_override=True,
                        reason="人工覆盖",
                    ),
                    MonitorOrganizePlanItem(
                        run_id=run.id,
                        fid="f5",
                        origin_name="仅规则.mkv",
                        origin_path="/待整理/仅规则.mkv",
                        status="needs_confirm",
                        media_type="movie",
                        title="仅规则",
                        identify_stage="rule",
                        reason="仅规则拆词",
                    ),
                ]
            )
            db.commit()

            all_res = organize_records.list_organize_records(db, identify_source="all")
            assert all_res["total"] == 5
            assert all_res["counts"]["ai_fallback"] == 2
            assert all_res["counts"]["ai_hit"] == 1
            assert all_res["counts"]["ai_miss"] == 1
            by_fid = {it["fid"]: it["identify_source"] for it in all_res["items"]}
            assert by_fid == {"f1": "ai_hit", "f2": "ai_miss", "f3": "tmdb", "f4": "manual", "f5": "rule"}

            ai_only = organize_records.list_organize_records(db, identify_source="ai")
            assert ai_only["total"] == 2
            assert {it["fid"] for it in ai_only["items"]} == {"f1", "f2"}

            works_ai = organize_records.list_organize_records(db, identify_source="ai", group_by="work")
            assert works_ai["total"] == 2
            assert sum(w["ai_hit_count"] for w in works_ai["works"]) == 1
            assert sum(w["ai_miss_count"] for w in works_ai["works"]) == 1
    finally:
        engine.dispose()


def test_v2583_telegram_community_footer_and_startup_message(monkeypatch) -> None:
    """v2.58.3: TG 交流群地址单一来源、环境变量覆盖/关闭、启动与首页消息尾部自动附带 @cloudautostrm。"""
    from app.core import version
    from app.services.telegram_bot.formatters import bot_startup_message, home_message, telegram_community_footer

    monkeypatch.delenv("APP_TELEGRAM_GROUP_URL", raising=False)
    assert version.get_telegram_group_url() == "https://t.me/cloudautostrm"
    assert version.get_telegram_group_handle() == "@cloudautostrm"
    assert "@cloudautostrm" in telegram_community_footer()
    assert "@cloudautostrm" in bot_startup_message("v2.58.3")
    assert "@cloudautostrm" in home_message()

    monkeypatch.setenv("APP_TELEGRAM_GROUP_URL", "")
    assert version.get_telegram_group_url() == ""
    assert telegram_community_footer() == ""

    monkeypatch.setenv("APP_TELEGRAM_GROUP_URL", "@my_custom_group")
    assert version.get_telegram_group_url() == "https://t.me/my_custom_group"
    assert version.get_telegram_group_handle() == "@my_custom_group"
    assert "@my_custom_group" in bot_startup_message()


def test_v2583_ai_top3_alias_enrichment_and_emby_notify_hook(tmp_path: Path, monkeypatch) -> None:
    """v2.58.3: AI 别名核验覆盖前 3 名候选（解决电锯人总集篇占第 1 位漏检）且 NFO 补全后触发 Emby 局部刷新。"""
    from app.models.strm_scrape import StrmScrapeItem
    from app.services.monitor_organize import ai_provider, identify
    from app.services.strm_scrape import scraper

    Session, engine = _make_file_session(tmp_path, "ai_top3_and_emby.db")
    try:
        monkeypatch.setattr(
            ai_provider,
            "load_ai_config",
            lambda db=None: ai_provider.AIConfig(
                enabled=True, base_url="https://ai.example/v1", model="deepseek-v4.1-flash", api_key="sk-test"
            ),
        )
        monkeypatch.setattr(
            ai_provider,
            "identify_with_ai",
            lambda **_kw: {
                "kind": "episode",
                "media_type": "tv",
                "is_pack": False,
                "is_variety": False,
                "tmdb_id": None,
                "season": 1,
                "episode": 1,
                "confidence": 0.96,
                "title": "电锯人",
                "search_queries": ["电锯人", "Chainsaw Man"],
                "year": 2022,
                "reason": "2022年TV动画电锯人",
            },
        )

        # 第 1 名返回 2025 总集篇（名字像但年份不同），第 2 名返回日文主标题正片 #114410（中文别名在 alternative_titles）
        def _fake_search(db, *, q: str, search_type: str = "multi", year=None, **_kw):
            if q in ("电锯人", "Chainsaw Man"):
                return (
                    True,
                    [
                        {"id": 999001, "media_type": "tv", "name": "电锯人 总集篇", "first_air_date": "2025-09-01"},
                        {"id": 114410, "media_type": "tv", "name": "チェンソーマン", "first_air_date": "2022-10-12"},
                    ],
                    1,
                    1,
                    2,
                )
            return True, [], 1, 1, 0

        def _fake_fetch_with_aliases(db, *, media_type: str, tmdb_id: int):
            if int(tmdb_id) == 114410:
                return {
                    "id": 114410,
                    "name": "チェンソーマン",
                    "first_air_date": "2022-10-12",
                    "alternative_titles": {"results": [{"iso_3166_1": "CN", "title": "电锯人"}]},
                    "translations": {"translations": [{"iso_3166_1": "CN", "data": {"name": "电锯人"}}]},
                }
            if int(tmdb_id) == 999001:
                return {"id": 999001, "name": "电锯人 总集篇", "first_air_date": "2025-09-01"}
            return None

        monkeypatch.setattr(identify, "tmdb_search", _fake_search)
        monkeypatch.setattr(identify, "_fetch_details_with_aliases", _fake_fetch_with_aliases)
        monkeypatch.setattr(identify, "_fetch_details", _fake_fetch_with_aliases)

        with Session() as db:
            res = identify.identify_file(
                db,
                file_name="[Sakurato] Chainsaw Man [01][1080p].strm",
                parent_dir="115/电视剧/日番/电锯人 (2022)/S01.1080P",
                media_type_hint="tv",
                use_tmdb=True,
                ai_enabled=True,
            )
            assert res.stage == "ai"
            assert res.tmdb_id == "114410"

            # 验证 scrape_items(notify_emby=True) 在写入 NFO 后向 Emby 入队局部目录刷新
            strm_root = tmp_path / "strm"
            ep_dir = strm_root / "115" / "电视剧" / "日番" / "电锯人 (2022)" / "Season 01"
            ep_dir.mkdir(parents=True, exist_ok=True)
            (ep_dir / "电锯人 S01E01.strm").write_text("http://example.local/dl2/1", encoding="utf-8")
            row = StrmScrapeItem(
                rel_path="115/电视剧/日番/电锯人 (2022)/Season 01/电锯人 S01E01.strm",
                file_name="电锯人 S01E01.strm",
                dir_rel="115/电视剧/日番/电锯人 (2022)/Season 01",
                media_type="tv",
                title="电锯人",
                year=2022,
                season=1,
                episode=1,
                tmdb_id=114410,
                status="pending",
            )
            db.add(row)
            db.commit()

            enqueued_dirs: list[list[str]] = []
            monkeypatch.setattr(
                scraper,
                "get_tmdb_detail_cached",
                lambda _db, *, media_type, tmdb_id, **_kw: (
                    True,
                    {"id": 114410, "name": "チェンソーマン", "first_air_date": "2022-10-12", "genres": []},
                    None,
                    None,
                    None,
                ),
            )
            monkeypatch.setattr(
                scraper,
                "_enqueue_emby_refresh_for_scraped_dirs",
                lambda _root, dirs, *, trigger="strm_scrape_nfo": (enqueued_dirs.append(sorted(dirs)) or True),
            )
            sres = scraper.scrape_items(
                db,
                item_ids=[row.id],
                mode="overwrite",
                download_images=False,
                notify_emby=True,
                strm_root=str(strm_root),
            )
            assert sres["scraped"] == 1
            assert sres["emby_refresh_queued"] is True
            assert enqueued_dirs == [["115/电视剧/日番/电锯人 (2022)"]]
    finally:
        engine.dispose()
