"""v2.60.2 全 10 盘协议、限流与双进程 Token 刷新锁防坑热修隔离回归测试（零迁移）。

覆盖全部 6 项修复：
1. 天翼 189 批量任务防静默吞失败（delete failedCount/remaining、move_files failedFileIdList 精准/全量兜底、query_task SHARE_SAVE 全败/部分失败）；
2. 三盘（天翼 189 / 移动 139 / 123 云盘）时间戳解析横向对齐（bool/<=0/13位毫秒/ISO时区/无时区UTC+8/139 14位&8位）+ 天翼单引号与 HTML 反转义；
3. 夸克 / UC 文件名 HTML 实体反转义（ls_dir / get_detail / 下载元数据 / get_fids / resolve_download_by_path）；
4. 百度 31034/110 错误码与 drive_op 高频限流词元精准归类（零误伤含数字文件名/fid）；
5. 移动 139 / CDN 直链过期时间解析补齐 e / exp（10 位秒 & 13 位毫秒，严格忽略 e=1 等短整数）；
6. 移动 139 与光鸭跨进程 token_refresh_lock_context 双检复用 DB 最新凭据、__lock_timeout__ 保护及 ephemeral_preview_credential_guard 兼容。
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db.base import Base
from app.extensions.adapters.baidu_adapter import BaiduAdapter
from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.adapters.guangya_adapter import GuangyaAdapter
from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.adapters.uc_adapter import UCAdapter
from app.extensions.runtime import adapter_credential_store as cred_store
from app.extensions.runtime.drive_op import DriveErrorKind, classify_drive_error
from app.models.drive_account import DriveAccount
from app.services.dl2_redirect_parts.primitives import _compute_link_expires_at, _parse_url_expiry


def _make_isolated_db(tmp_path: Path, name: str):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        future=True,
        poolclass=NullPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)
    return engine, SessionCls


class _DummyResp:
    def __init__(self, payload: Any, *, status_code: int = 200, cookies: dict[str, str] | None = None):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload, ensure_ascii=False)
        self.cookies = _DummyCookieJar(cookies or {})

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _DummyCookieJar:
    def __init__(self, data: dict[str, str]):
        self._data = dict(data)

    def get_dict(self) -> dict[str, str]:
        return dict(self._data)


# =====================================================================
# 1. 天翼 189 批量任务防静默吞失败
# =====================================================================


def test_cloud189_delete_fails_on_failed_count_and_remaining(monkeypatch: pytest.MonkeyPatch) -> None:
    ad = Cloud189Adapter(no_login=True)
    monkeypatch.setattr(ad, "_ensure_login", lambda: None)
    monkeypatch.setattr(ad, "_get_file_info", lambda fid: {"fileId": fid, "fileName": f"{fid}.mkv", "isFolder": False})
    monkeypatch.setattr(ad, "_open_batch_create_task", lambda *_a, **_kw: "task_del_1")
    monkeypatch.setattr("app.extensions.adapters.cloud189_adapter.time.sleep", lambda _s: None)

    # 1) failedCount > 0 不得返 code=0 伪绿
    monkeypatch.setattr(
        ad,
        "_open_batch_check_task",
        lambda *_a, **_kw: {"taskStatus": 4, "failedCount": 1, "failedFileIdList": ["f1"]},
    )
    res_fail = ad.delete(["f1", "f2"])
    assert res_fail["code"] == 1
    assert "failedCount=1" in res_fail["message"]
    assert "f1" in res_fail["message"]

    # 2) failedCount=0 但 verify 后仍有 remaining 残留 -> 必返 code=1 并给出 remaining 详情
    monkeypatch.setattr(
        ad,
        "_open_batch_check_task",
        lambda *_a, **_kw: {"taskStatus": 4, "failedCount": 0},
    )
    res_rem = ad.delete(["f1"])
    assert res_rem["code"] == 1
    assert "remaining" in res_rem["message"]
    assert "f1" in res_rem["message"]


def test_cloud189_move_files_fallback_only_failed_or_all(monkeypatch: pytest.MonkeyPatch) -> None:
    ad = Cloud189Adapter(no_login=True)
    monkeypatch.setattr(ad, "_ensure_login", lambda: None)
    monkeypatch.setattr(ad, "_get_file_info", lambda fid: {"fileId": fid, "fileName": f"{fid}.mkv", "isFolder": False})
    monkeypatch.setattr(ad, "_open_batch_create_task", lambda *_a, **_kw: "task_mv_1")
    monkeypatch.setattr("app.extensions.adapters.cloud189_adapter.time.sleep", lambda _s: None)

    moved_single: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ad,
        "_move_single_file_open",
        lambda fid, target: moved_single.append((fid, target)) or {"res_code": 0},
    )

    # 1) 提供 failedFileIdList -> 优先仅对失败项单移兜底
    monkeypatch.setattr(
        ad,
        "_open_batch_check_task",
        lambda *_a, **_kw: {"taskStatus": 4, "failedCount": 1, "failedFileIdList": ["f2"]},
    )
    res1 = ad.move_files(["f1", "f2"], "dest_dir")
    assert res1["code"] == 0
    assert res1["data"]["fallback"] == "moveFile"
    assert moved_single == [("f2", "dest_dir")]

    # 2) 仅报 failedCount>0 无 failedFileIdList -> 对全部 cleaned_fids 兜底
    moved_single.clear()
    monkeypatch.setattr(
        ad,
        "_open_batch_check_task",
        lambda *_a, **_kw: {"taskStatus": 4, "failCount": 1},
    )
    res2 = ad.move_files(["f1", "f2"], "dest_dir")
    assert res2["code"] == 0
    assert moved_single == [("f1", "dest_dir"), ("f2", "dest_dir")]


def test_cloud189_share_save_query_task_full_and_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    ad = Cloud189Adapter(no_login=True)
    monkeypatch.setattr(ad, "_ensure_login", lambda: None)
    monkeypatch.setattr("app.extensions.adapters.cloud189_adapter.time.sleep", lambda _s: None)

    # 1) failedCount > 0 且 successedFileIdList 为空 -> 返 code=1
    monkeypatch.setattr(
        ad,
        "_check_batch_task",
        lambda *_a, **_kw: {"taskStatus": 4, "failedCount": 2, "successedFileIdList": []},
    )
    res_all_fail = ad.query_task("task_save_fail")
    assert res_all_fail["code"] == 1
    assert "failedCount=2" in res_all_fail["message"]

    # 2) 部分失败 -> 返 code=0 但显式透出告警与失败数
    monkeypatch.setattr(
        ad,
        "_check_batch_task",
        lambda *_a, **_kw: {
            "taskStatus": 4,
            "failedCount": 1,
            "failedFileIdList": ["bad_1"],
            "successedFileIdList": ["ok_1"],
        },
    )
    res_partial = ad.query_task("task_save_partial")
    assert res_partial["code"] == 0
    assert res_partial["data"]["save_as"]["save_as_top_fids"] == ["ok_1"]
    assert res_partial["data"]["failed_count"] == 1
    assert res_partial["data"]["partial_failure"] is True
    assert "failedCount=1" in res_partial["message"]


# =====================================================================
# 2. 三盘时间戳横向对齐 + 天翼单引号/HTML 反转义
# =====================================================================


def test_three_drives_timestamp_alignment_and_cloud189_name_unescape(monkeypatch: pytest.MonkeyPatch) -> None:
    c189 = Cloud189Adapter(no_login=True)
    c139 = Cloud139Adapter(no_login=True)
    p123 = Pan123Adapter(no_login=True)

    parsers = [
        ("cloud189", c189._parse_time_to_ts),
        ("cloud139", c139._parse_timestamp),
        ("123pan", p123._parse_time_to_ts),
    ]

    expected_bj_utc = int(datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    expected_utc_8h = int(datetime(2026, 5, 1, 8, 0, 0, tzinfo=timezone.utc).timestamp())

    for label, fn in parsers:
        # bool / <=0 均拒收返回 0
        assert fn(True) == 0, label
        assert fn(False) == 0, label
        assert fn(0) == 0, label
        assert fn(-100) == 0, label
        assert fn("-5") == 0, label
        assert fn("0") == 0, label
        assert fn(None) == 0, label
        assert fn("") == 0, label
        # 13 位毫秒级整数 & 纯数字串 -> // 1000
        assert fn(1700000000123) == 1700000000, label
        assert fn("1700000000999") == 1700000000, label
        # 10 位秒级保持不变
        assert fn(1700000000) == 1700000000, label
        assert fn("1700000000") == 1700000000, label
        # 无时区字符串按东八区 UTC+8 解析
        assert fn("2026-05-01 08:00:00") == expected_bj_utc, label
        assert fn("2026-05-01T08:00:00") == expected_bj_utc, label
        # 带时区 ISO 串保留原 tzinfo（UTC 08:00 比东八区 08:00 晚 8 小时）
        assert fn("2026-05-01T08:00:00Z") == expected_utc_8h, label
        assert fn("2026-05-01T08:00:00+00:00") == expected_utc_8h, label

    # 移动 139 特有 14 位 & 8 位紧凑日期字符串按东八区 UTC+8 解析
    assert c139._parse_timestamp("20260501080000") == expected_bj_utc
    assert c139._parse_timestamp("20260501") == int(datetime(2026, 4, 30, 16, 0, 0, tzinfo=timezone.utc).timestamp())

    # 天翼单引号与 HTML 实体反转义
    assert Cloud189Adapter._normalize_cloud189_name(r"Tom\'s &amp; Jerry&#39;s.mkv") == "Tom's & Jerry's.mkv"
    assert Cloud189Adapter._normalize_cloud189_name(r"Director\&apos;s Cut.mp4") == "Director's Cut.mp4"

    monkeypatch.setattr(c189, "_ensure_login", lambda: None)
    monkeypatch.setattr(
        c189,
        "_request_json",
        lambda *_a, **_kw: {
            "res_code": 0,
            "fileListAO": {
                "count": 1,
                "folderList": [],
                "fileList": [
                    {
                        "id": "fid_189",
                        "name": r"Tom\'s &amp; Jerry.mkv",
                        "size": 1024,
                        "lastOpTime": "2026-05-01 08:00:00",
                    }
                ],
            },
        },
    )
    ls_res = c189.ls_dir("folder_1")
    assert ls_res["code"] == 0
    assert ls_res["data"]["list"][0]["file_name"] == "Tom's & Jerry.mkv"
    assert ls_res["data"]["list"][0]["updated_at"] == expected_bj_utc


# =====================================================================
# 3. 夸克 / UC 文件名 HTML 实体反转义与路径查找
# =====================================================================


def test_quark_and_uc_html_unescape_and_path_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    # --- Quark ---
    q = QuarkAdapter(cookie="k=v", no_login=True)
    sent_quark_paths: list[list[str]] = []

    def _fake_quark_send(method: str, url: str, **kwargs):
        if "/file/sort" in url:
            return _DummyResp(
                {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "q_dir", "file_name": "Tom &amp; Jerry", "dir": True},
                            {"fid": "q_f1", "file_name": "S01E01 &amp; Extra&#39;s.mkv", "dir": False},
                        ]
                    },
                    "metadata": {"_total": 2},
                }
            )
        if "/share/sharepage/detail" in url:
            return _DummyResp(
                {
                    "code": 0,
                    "data": {"list": [{"fid": "q_sf1", "file_name": "A &amp; B.mkv", "dir": False}]},
                    "metadata": {"_total": 1},
                }
            )
        if "/file/info/path_list" in url:
            sent_quark_paths.append(list((kwargs.get("json") or {}).get("file_path") or []))
            return _DummyResp(
                {
                    "code": 0,
                    "data": [{"fid": "q_f1", "file_path": "/Tom &amp; Jerry/S01E01 &amp; Extra&#39;s.mkv"}],
                }
            )
        raise AssertionError(f"unexpected quark url: {url}")

    monkeypatch.setattr(q, "_send_request", _fake_quark_send)
    monkeypatch.setattr(
        q,
        "download",
        lambda fids: (
            {
                "code": 0,
                "data": [{"fid": fids[0], "file_name": "S01E01 &amp; Extra&#39;s.mkv", "size": 2048, "download_url": "https://cdn.example/q.mkv"}],
            },
            [],
        ),
    )

    q_ls = q.ls_dir("0")
    assert [it["file_name"] for it in q_ls["data"]["list"]] == ["Tom & Jerry", "S01E01 & Extra's.mkv"]

    q_sh = q.get_detail("pwd", "st", "0")
    assert q_sh["data"]["list"][0]["file_name"] == "A & B.mkv"

    q_fids = q.get_fids(["/Tom &amp; Jerry/S01E01 &amp; Extra&#39;s.mkv"])
    assert sent_quark_paths == [["/Tom & Jerry/S01E01 & Extra's.mkv"]]
    assert q_fids[0]["file_path"] == "/Tom & Jerry/S01E01 & Extra's.mkv"

    q_dl = q.resolve_download_by_path("/Tom & Jerry/S01E01 & Extra's.mkv", download_api="web")
    assert q_dl["file_name"] == "S01E01 & Extra's.mkv"

    # --- UC ---
    uc = UCAdapter(cookie="k=v", no_login=True)
    sent_uc_paths: list[list[str]] = []

    def _fake_uc_send(method: str, url: str, **kwargs):
        if "/file/sort" in url:
            return _DummyResp(
                {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "u_dir", "file_name": "Rock &amp; Roll", "dir": True},
                            {"fid": "u_f1", "file_name": "Live &amp; Unplugged.mkv", "dir": False},
                        ]
                    },
                    "metadata": {"_total": 2},
                }
            )
        if "/share/sharepage/detail" in url:
            return _DummyResp(
                {
                    "code": 0,
                    "data": {"list": [{"fid": "u_sf1", "file_name": "C &amp; D.mkv", "dir": False}]},
                    "metadata": {"_total": 1},
                }
            )
        if "/file/info/path_list" in url:
            sent_uc_paths.append(list((kwargs.get("json") or {}).get("file_path") or []))
            return _DummyResp(
                {
                    "code": 0,
                    "data": [{"fid": "u_f1", "file_path": "/Rock &amp; Roll/Live &amp; Unplugged.mkv"}],
                }
            )
        if "/file/download" in url:
            return _DummyResp(
                {
                    "code": 0,
                    "data": [{"fid": "u_f1", "file_name": "Live &amp; Unplugged.mkv", "size": 4096, "download_url": "https://cdn.example/u.mkv"}],
                }
            )
        raise AssertionError(f"unexpected uc url: {url}")

    monkeypatch.setattr(uc, "_send_request", _fake_uc_send)

    u_ls = uc.ls_dir("0")
    assert [it["file_name"] for it in u_ls["data"]["list"]] == ["Rock & Roll", "Live & Unplugged.mkv"]

    u_sh = uc.get_detail("pwd", "st", "0")
    assert u_sh["data"]["list"][0]["file_name"] == "C & D.mkv"

    u_fids = uc.get_fids(["/Rock &amp; Roll/Live &amp; Unplugged.mkv"])
    assert sent_uc_paths == [["/Rock & Roll/Live & Unplugged.mkv"]]
    assert u_fids[0]["file_path"] == "/Rock & Roll/Live & Unplugged.mkv"

    u_dl = uc.resolve_download_by_path("/Rock & Roll/Live & Unplugged.mkv")
    assert u_dl["file_name"] == "Live & Unplugged.mkv"


# =====================================================================
# 4. 百度 31034 / 110 及热门高频限流码精准归类（不误伤文件名/fid）
# =====================================================================


def test_baidu_error_codes_and_rate_limit_classification_precision() -> None:
    assert BaiduAdapter.ERROR_CODES[31034] == "命中接口频控限制（31034），请稍后重试"
    assert BaiduAdapter.ERROR_CODES[110] == "Access Token 无效或已过期"

    baidu = BaiduAdapter(no_login=True)
    rate_limit_samples = [
        baidu._get_error_message(31034),
        "Baidu API error: errno=31034",
        "Upstream failed code=31034",
        "hit interface limit please retry later",
        "今日请求已达访问上限",
        "115 OpenAPI err 40140121",
        "quark error code=23018",
        "errno=23018 share throttle",
        "HTTP 405 Method Not Allowed from 115",
        "upstream returned status=405",
        "code=405 blocked temporarily",
    ]
    for sample in rate_limit_samples:
        classified = classify_drive_error(sample)
        assert classified.kind == DriveErrorKind.RATE_LIMIT, f"expected RATE_LIMIT for: {sample!r}"
        assert classified.retryable is True

    # 确认风控码 40501 与 115 鉴权码 40140125 未被误改分类
    assert classify_drive_error("code=40501 risk").kind == DriveErrorKind.RISK_CONTROL
    assert classify_drive_error("115 OpenAPI code=40140125").kind == DriveErrorKind.AUTH

    # 严禁误伤含 31034 / 405 / 23018 数字的文件名或 fid
    non_rate_limit_samples = [
        "resolve failed for /Movies/Movie.31034.2025.mkv",
        "stat error on /Anime/One.Piece.EP405.1080p.mp4",
        "unexpected payload for fid=23018999",
    ]
    for sample in non_rate_limit_samples:
        classified = classify_drive_error(sample)
        assert classified.kind != DriveErrorKind.RATE_LIMIT, f"false positive RATE_LIMIT for: {sample!r}"


# =====================================================================
# 5. 移动 139 / CDN 直链过期时间解析补齐 e / exp 与毫秒戳
# =====================================================================


def test_parse_url_expiry_supports_e_exp_seconds_and_ms_and_ignores_short_ints() -> None:
    assert _parse_url_expiry("https://cdn.139.example/v.mkv?e=1780000000&sig=abc") == 1780000000.0
    assert _parse_url_expiry("https://cdn.139.example/v.mkv?exp=1780000500&sig=abc") == 1780000500.0
    assert _parse_url_expiry("https://cdn.139.example/v.mkv?e=1780000000123") == pytest.approx(1780000000.123)
    assert _parse_url_expiry("https://cdn.139.example/v.mkv?exp=1780000500500") == pytest.approx(1780000500.5)

    # 严格忽略短整数（如 e=1）与越界大整数
    assert _parse_url_expiry("https://cdn.139.example/v.mkv?e=1&exp=3600") is None
    assert _parse_url_expiry("https://cdn.139.example/v.mkv?e=99999999999999") is None

    # 短效直链自动收紧缓存 TTL 并预留 60s 缓冲
    now_ts = 1780000000.0
    short_url = f"https://cdn.139.example/v.mkv?e={int(now_ts + 300)}"
    eff_exp = _compute_link_expires_at(short_url, ttl_seconds=1800.0, now_ts=now_ts)
    assert eff_exp == pytest.approx(now_ts + 240.0)


# =====================================================================
# 6. 移动 139 与光鸭双进程 token_refresh_lock_context 复检与防竞态
# =====================================================================


def _build_cloud139_basic_auth(phone: str, exp_ms: int, suffix: str = "tok") -> str:
    raw = f"mobile:{phone}:id1|id2|{suffix}|{exp_ms}"
    return "Basic " + base64.b64encode(raw.encode("utf-8")).decode("utf-8")


def test_guangya_token_refresh_lock_reuses_db_and_guards_timeout_and_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, SessionCls = _make_isolated_db(tmp_path, "v2602_guangya_lock.db")
    try:
        monkeypatch.setattr(cred_store, "SessionLocal", SessionCls)
        with SessionCls() as db:
            acc = DriveAccount(
                name="gy_prod",
                drive_type="guangya",
                cookie="",
                config_json=json.dumps(
                    {
                        "access_token": "at_fresh_from_worker_a",
                        "refresh_token": "rt_fresh_from_worker_a",
                        "device_id": "did_worker_a",
                    },
                    ensure_ascii=False,
                ),
                enabled=True,
            )
            db.add(acc)
            db.commit()

        adapter = GuangyaAdapter(
            config={"access_token": "at_stale", "refresh_token": "rt_stale", "device_id": "did_old"},
            account_name="gy_prod",
            no_login=True,
        )
        upstream_calls: list[str] = []

        def _forbid_post(url: str, *args, **kwargs):
            upstream_calls.append(url)
            raise AssertionError("should have reused fresh DB token without calling upstream")

        monkeypatch.setattr("app.extensions.adapters.guangya_adapter.requests.post", _forbid_post)

        # 1) 双检命中 DB 新 token：零上游 HTTP 请求，直接复用并同步内存配置
        res = adapter._client.refresh_token(failed_access_token="at_stale")
        assert res["reused"] is True
        assert adapter._client.token == "at_fresh_from_worker_a"
        assert adapter._client.refresh_token_value == "rt_fresh_from_worker_a"
        assert adapter.config["access_token"] == "at_fresh_from_worker_a"
        assert upstream_calls == []

        # 2) __lock_timeout__ 且 DB 未刷新 -> 抛出锁超时保护，不发起并发刷新
        @contextmanager
        def _fake_timeout_lock(*_a, **_kw):
            yield {"__lock_timeout__": True, "access_token": "at_fresh_from_worker_a"}

        monkeypatch.setattr(cred_store, "token_refresh_lock_context", _fake_timeout_lock)
        with pytest.raises(RuntimeError, match="锁竞争超时"):
            adapter._client.refresh_token(failed_access_token="at_fresh_from_worker_a")
        assert upstream_calls == []

        # 3) ephemeral_preview_credential_guard 生效时不绕过沙箱（不读 DB、不落库）
        monkeypatch.undo()
        monkeypatch.setattr(cred_store, "SessionLocal", SessionCls)
        preview_posts: list[str] = []

        def _mock_preview_post(url: str, *args, **kwargs):
            preview_posts.append(url)
            return _DummyResp({"access_token": "at_preview_only", "refresh_token": "rt_preview_only", "expires_in": 3600})

        monkeypatch.setattr("app.extensions.adapters.guangya_adapter.requests.post", _mock_preview_post)
        preview_adapter = GuangyaAdapter(
            config={"access_token": "at_stale", "refresh_token": "rt_stale", "device_id": "did_old"},
            account_name="gy_prod",
            no_login=True,
        )
        with cred_store.ephemeral_preview_credential_guard():
            preview_adapter._client.refresh_token(failed_access_token="at_stale")
        assert len(preview_posts) == 1
        with SessionCls() as db:
            row = db.query(DriveAccount).filter_by(name="gy_prod").first()
            assert json.loads(row.config_json)["access_token"] == "at_fresh_from_worker_a"
    finally:
        engine.dispose()


def test_cloud139_token_refresh_lock_reuses_db_and_guards_timeout_and_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, SessionCls = _make_isolated_db(tmp_path, "v2602_cloud139_lock.db")
    try:
        monkeypatch.setattr(cred_store, "SessionLocal", SessionCls)
        now_ms = int(time.time() * 1000)
        stale_auth = _build_cloud139_basic_auth("13800138000", now_ms + 24 * 3600 * 1000, suffix="old")
        fresh_auth = _build_cloud139_basic_auth("13800138000", now_ms + 25 * 24 * 3600 * 1000, suffix="new")

        with SessionCls() as db:
            acc = DriveAccount(
                name="c139_prod",
                drive_type="cloud139",
                cookie="",
                config_json=json.dumps({"authorization": fresh_auth}, ensure_ascii=False),
                enabled=True,
            )
            db.add(acc)
            db.commit()

        adapter = Cloud139Adapter(
            config={"authorization": stale_auth},
            account_name="c139_prod",
            no_login=True,
        )
        upstream_calls: list[str] = []

        def _forbid_req(*args, **kwargs):
            upstream_calls.append("called")
            raise AssertionError("should have reused fresh DB authorization without upstream call")

        monkeypatch.setattr(adapter, "_request_json", _forbid_req)
        monkeypatch.setattr(adapter._session, "request", _forbid_req)

        # 1) 双检命中 DB 新 authorization：零上游请求直接复用
        refreshed = adapter._refresh_authorization_token()
        assert refreshed == fresh_auth
        assert adapter._authorization == fresh_auth
        assert adapter.config["authorization"] == fresh_auth
        assert upstream_calls == []

        # 2) __lock_timeout__ 且 DB 未变更 -> 抛锁超时异常，不发上游刷新
        adapter2 = Cloud139Adapter(
            config={"authorization": stale_auth},
            account_name="c139_prod",
            no_login=True,
        )
        monkeypatch.setattr(adapter2, "_request_json", _forbid_req)
        monkeypatch.setattr(adapter2._session, "request", _forbid_req)

        @contextmanager
        def _fake_timeout_lock(*_a, **_kw):
            yield {"__lock_timeout__": True, "authorization": stale_auth}

        monkeypatch.setattr(cred_store, "token_refresh_lock_context", _fake_timeout_lock)
        with pytest.raises(RuntimeError, match="锁竞争超时"):
            adapter2._refresh_authorization_token()
        assert upstream_calls == []

        # 3) ephemeral_preview_credential_guard 生效时不读 DB 也不覆盖 DB
        monkeypatch.undo()
        monkeypatch.setattr(cred_store, "SessionLocal", SessionCls)
        adapter3 = Cloud139Adapter(
            config={"authorization": stale_auth},
            account_name="c139_prod",
            no_login=True,
        )
        new_preview_token = f"id1|id2|preview|{now_ms + 20 * 24 * 3600 * 1000}"
        monkeypatch.setattr(
            adapter3,
            "_request_json",
            lambda *_a, **_kw: {"code": "0", "success": True, "data": {"token": new_preview_token}},
        )
        with cred_store.ephemeral_preview_credential_guard():
            res_preview = adapter3._refresh_authorization_token()
        assert res_preview != stale_auth
        with SessionCls() as db:
            row = db.query(DriveAccount).filter_by(name="c139_prod").first()
            assert json.loads(row.config_json)["authorization"] == fresh_auth
    finally:
        engine.dispose()
