"""v2.47.0 Phase 2 PB 级协议跃迁回归测试。

覆盖四大支柱：
1. 115 官方 OpenAPI（/open/ufile/files、/open/ufile/downurl、refreshToken 自动续期）与 life_behavior 秒级增量同步；
2. 123 云盘官方 OpenAPI V2（5 分钟预过期 Token 缓存复用、/api/v2/file/list lastFileId=-1 终止与 trashed 过滤、download_info 与 Web 回退）；
3. 阿里云盘 OpenAPI openFile/list（limit=200 + v3 回退）与百度网盘二级目录分治 listall（根禁止护栏 + Fail-Closed 回退 BFS）；
4. `.strm` 可选直链锚点（?fid= / ?pc=）生成与 `/dl2/` O(1) 零查 lsdir_cache 秒播、失效锚点回退及鉴权顺序校验。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache


class _DummyResp:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload, ensure_ascii=False)
        self.headers: dict[str, str] = {}

    def json(self) -> dict:
        return self._payload


def _make_isolated_db(tmp_path: Path):
    db_file = tmp_path / "v2470_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    Base.metadata.create_all(engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


# ---------------------------------------------------------------------------
#  Pillar 1: 115 Official OpenAPI + life_behavior 秒级增量
# ---------------------------------------------------------------------------


def test_115_openapi_ls_dir_refresh_and_downurl(monkeypatch):
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter

    adapter = Cloud115Adapter(
        cookie="UID=1_A1_1; CID=c; SEID=s",
        config={
            "cookie": "UID=1_A1_1; CID=c; SEID=s",
            "open_access_token": "expired_tok",
            "open_refresh_token": "ref_tok_1",
        },
        account_name="115_main",
        no_login=True,
    )
    monkeypatch.setattr(adapter, "_persist_openapi_tokens", lambda: None)

    calls: list[tuple[str, str, dict]] = []

    def fake_request(session, method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/open/ufile/files"):
            auth_h = (kwargs.get("headers") or {}).get("Authorization", "")
            if auth_h == "Bearer expired_tok":
                return _DummyResp({"state": False, "code": 40140125, "message": "token expired"}, status_code=401)
            assert auth_h == "Bearer fresh_tok"
            assert kwargs["params"]["limit"] == 200
            return _DummyResp(
                {
                    "state": True,
                    "count": 2,
                    "data": [
                        {"fid": "101", "fn": "Movies", "fc": "0", "pc": "pc_dir", "fs": 0, "upt": 1700000000},
                        {"fid": "102", "fn": "Demo.mkv", "fc": "1", "pc": "pc_demo", "fs": 4096, "sha1": "ABCDEF", "upt": 1700000100, "ico": "mkv"},
                    ],
                }
            )
        if url.endswith("/open/refreshToken"):
            assert kwargs["data"]["refresh_token"] == "ref_tok_1"
            return _DummyResp(
                {
                    "state": True,
                    "data": {
                        "access_token": "fresh_tok",
                        "refresh_token": "ref_tok_2",
                        "expires_in": 7200,
                    },
                }
            )
        if url.endswith("/open/ufile/downurl"):
            assert kwargs["data"]["pick_code"] == "pc_demo"
            assert (kwargs.get("headers") or {}).get("Authorization") == "Bearer fresh_tok"
            return _DummyResp(
                {
                    "state": True,
                    "data": {
                        "102": {"url": {"url": "https://cdn115.example/demo.mkv?k=1"}},
                    },
                }
            )
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(adapter, "_request", fake_request)

    res = adapter.ls_dir("0")
    assert res["code"] == 0
    items = res["data"]["list"]
    assert len(items) == 2
    assert items[0]["dir"] is True and items[0]["fid"] == "101" and items[0]["file_name"] == "Movies"
    assert items[1]["dir"] is False and items[1]["fid"] == "102" and items[1]["pickcode"] == "pc_demo"
    assert items[1]["sha1"] == "ABCDEF" and items[1]["size"] == 4096
    assert adapter._open_access_token == "fresh_tok"
    assert adapter._open_refresh_token == "ref_tok_2"

    dl_url = adapter.get_download_url_by_fid("102", user_agent="Infuse/7.7", pickcode="pc_demo")
    assert dl_url == "https://cdn115.example/demo.mkv?k=1"


def test_115_life_behavior_delta_sync_and_fail_closed_cursor(tmp_path, monkeypatch):
    from app.services.lsdir_engine import delta_115

    engine, SessionCls = _make_isolated_db(tmp_path)
    monkeypatch.setattr(delta_115, "_cursor_file_path", lambda aid: tmp_path / f"cursor_{aid}.json")

    with SessionCls() as db:
        acc = DriveAccount(name="115_delta", drive_type="115", cookie="UID=1", enabled=True, runtime_status="active")
        db.add(acc)
        db.flush()
        acc_id = int(acc.id)
        db.add(
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="115",
                parent_fid="0",
                fid="2001",
                full_path="/video/Movies",
                name="Movies",
                is_dir=True,
                scanned_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
        db.commit()

        class _Fake115Adapter:
            def __init__(self, fail_ls: bool = False):
                self.is_active = True
                self.fail_ls = fail_ls
                self.ls_calls: list[str] = []

            def list_life_behavior_events(self, *, begin_time: int, end_time: int = 0, limit: int = 100):
                return {
                    "ok": True,
                    "events": [
                        {"id": "e1", "behavior_type": 1, "file_id": "9001", "parent_id": "2001", "file_name": "New.mkv", "update_time": begin_time + 10, "is_dir": False},
                        {"id": "e2", "behavior_type": 99, "file_id": "9002", "parent_id": "2001", "file_name": "ViewOnly.mkv", "update_time": begin_time + 11, "is_dir": False},
                    ],
                    "raw_count": 2,
                    "max_time": begin_time + 11,
                }

            def ls_dir(self, pdir_fid: str, max_items: int = 0):
                self.ls_calls.append(pdir_fid)
                if self.fail_ls:
                    return {"code": 500, "message": "upstream err", "data": {"list": []}}
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "9001", "file_name": "New.mkv", "dir": False, "size": 12345, "pickcode": "pc9001"},
                        ]
                    },
                }

        # 1) 失败时 Fail-Closed：绝不推进游标
        res_fail = delta_115.sync_115_life_behavior_delta(
            db, acc_id, since_ts=1700000000, trigger_strm=False, adapter=_Fake115Adapter(fail_ls=True)
        )
        assert res_fail["ok"] is False
        assert res_fail["failed_dirs"] == 1
        assert res_fail["cursor_ts"] == 1700000000
        assert delta_115.load_115_life_cursor(acc_id) == {}

        # 2) 成功时定向刷新并落库 + 推进游标
        fake_ok = _Fake115Adapter(fail_ls=False)
        res_ok = delta_115.sync_115_life_behavior_delta(
            db, acc_id, since_ts=1700000000, trigger_strm=False, adapter=fake_ok
        )
        assert res_ok["ok"] is True
        assert fake_ok.ls_calls == ["2001"]
        assert res_ok["refreshed_dirs"] == 1
        assert res_ok["cached_items"] == 1
        assert res_ok["cursor_ts"] > 1700000000
        assert delta_115.load_115_life_cursor(acc_id)["last_event_ts"] == res_ok["cursor_ts"]

        cached = db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.full_path == "/video/Movies/New.mkv",
            )
        ).scalar_one()
        assert cached.fid == "9001"
        assert cached.pick_code == "pc9001"

    engine.dispose()


# ---------------------------------------------------------------------------
#  Pillar 2: 123pan Official OpenAPI V2
# ---------------------------------------------------------------------------


def test_123pan_openapi_v2_token_reuse_trashed_filter_and_download(monkeypatch):
    from app.extensions.adapters.pan123_adapter import Pan123Adapter

    adapter = Pan123Adapter(
        config={
            "open_client_id": "cid_123",
            "open_client_secret": "sec_123",
            "authorization": "Bearer web_fallback_tok",
        },
        account_name="123_open",
        no_login=True,
    )
    monkeypatch.setattr(adapter, "_save_cookie_string", lambda: None)
    monkeypatch.setattr(adapter, "_throttle_request", lambda: None)

    token_fetches = 0

    def fake_retry(method, url, **kwargs):
        nonlocal token_fetches
        if url.endswith("/api/v1/access_token"):
            token_fetches += 1
            assert (kwargs.get("headers") or {}).get("Platform") == "open_platform"
            exp_iso = datetime.fromtimestamp(time.time() + 7200, tz=timezone.utc).isoformat()
            return _DummyResp({"code": 0, "data": {"accessToken": "open_tok_abc", "expiredAt": exp_iso}})
        if url.endswith("/api/v2/file/list"):
            hdrs = kwargs.get("headers") or {}
            assert hdrs.get("Platform") == "open_platform"
            assert hdrs.get("Authorization") == "Bearer open_tok_abc"
            params = kwargs.get("params") or {}
            if not params.get("lastFileId"):
                return _DummyResp(
                    {
                        "code": 0,
                        "data": {
                            "lastFileId": 200,
                            "fileList": [
                                {"fileId": 100, "filename": "Keep.mkv", "type": 0, "size": 500, "etag": "e1", "trashed": 0},
                                {"fileId": 101, "filename": "Deleted.mkv", "type": 0, "size": 600, "etag": "e2", "trashed": 1},
                            ],
                        },
                    }
                )
            assert params["lastFileId"] == 200
            return _DummyResp(
                {
                    "code": 0,
                    "data": {
                        "lastFileId": -1,
                        "fileList": [
                            {"fileId": 201, "filename": "SubDir", "type": 1, "size": 0, "etag": "", "trashed": 0},
                        ],
                    },
                }
            )
        if url.endswith("/api/v1/file/download_info"):
            assert kwargs["params"]["fileId"] == 100
            return _DummyResp({"code": 0, "data": {"downloadUrl": "https://dl123.example/keep.mkv"}})
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(adapter, "_request_with_retry", fake_retry)

    res1 = adapter.ls_dir("0")
    assert res1["code"] == 0
    names = [it["file_name"] for it in res1["data"]["list"]]
    assert names == ["Keep.mkv", "SubDir"]  # trashed==1 已过滤
    assert res1["metadata"]["_api"] == "openapi_v2"

    # 再次列目录与获取直链均复用缓存 token，不得重复调用 access_token
    dl_url = adapter.get_download_url_by_fid("100")
    assert dl_url == "https://dl123.example/keep.mkv"
    assert token_fetches == 1


def test_123pan_openapi_v2_falls_back_to_web_when_unavailable(monkeypatch):
    from app.extensions.adapters.pan123_adapter import Pan123Adapter

    adapter = Pan123Adapter(
        config={
            "open_client_id": "cid_123",
            "open_client_secret": "sec_123",
            "authorization": "Bearer web_tok",
        },
        account_name="123_fb",
        no_login=True,
    )
    adapter.is_active = True
    monkeypatch.setattr(adapter, "_openapi_request", lambda *a, **kw: {"code": 500, "message": "openapi down", "data": None})
    monkeypatch.setattr(
        adapter,
        "_request",
        lambda method, path, **kw: {
            "code": 0,
            "data": {"Next": "-1", "InfoList": [{"FileId": 77, "FileName": "WebMovie.mp4", "Type": 0, "Size": 10}]},
        },
    )
    res = adapter.ls_dir("0")
    assert res["code"] == 0
    assert [it["file_name"] for it in res["data"]["list"]] == ["WebMovie.mp4"]


# ---------------------------------------------------------------------------
#  Pillar 3: Aliyun OpenAPI ls_dir + Baidu Level-2 Divided listall
# ---------------------------------------------------------------------------


def test_aliyun_openapi_ls_dir_and_v3_fallback(monkeypatch):
    from app.extensions.adapters.aliyun_adapter import AliyunAdapter, AliyunToken

    adapter = AliyunAdapter(
        cookie="rt_1",
        config={"refresh_token": "rt_1", "open_access_token": "ali_open_tok"},
        account_name="ali_1",
        no_login=True,
    )
    adapter._token = AliyunToken(
        {"access_token": "web_at", "refresh_token": "rt_1", "default_drive_id": "drv_1", "expires_in": 7200}
    )
    monkeypatch.setattr(adapter, "_ensure_token_valid", lambda: True)
    monkeypatch.setattr(adapter, "_throttle_request", lambda: None)

    def fake_retry(method, url, **kwargs):
        assert url.endswith("/adrive/v1.0/openFile/list")
        assert kwargs["json"]["limit"] == 200
        assert kwargs["headers"]["Authorization"] == "Bearer ali_open_tok"
        if not kwargs["json"]["marker"]:
            return _DummyResp(
                {
                    "items": [{"file_id": "f1", "name": "A.mkv", "type": "file", "size": 100}],
                    "next_marker": "m2",
                }
            )
        return _DummyResp(
            {
                "items": [{"file_id": "f2", "name": "B.mkv", "type": "file", "size": 200}],
                "next_marker": "",
            }
        )

    monkeypatch.setattr(adapter, "_request_with_retry", fake_retry)
    res = adapter.ls_dir("0")
    assert res["code"] == 0
    assert res["metadata"]["_api"] == "openapi"
    assert [it["file_name"] for it in res["data"]["list"]] == ["A.mkv", "B.mkv"]

    # 异常时回退 v3 客户端接口
    monkeypatch.setattr(adapter, "_request_with_retry", lambda *a, **kw: _DummyResp({"code": "AccessTokenInvalid"}, status_code=401))
    monkeypatch.setattr(
        adapter,
        "_request",
        lambda *a, **kw: _DummyResp({"items": [{"file_id": "f3", "name": "V3Fallback.mkv", "type": "file", "size": 300}]}),
    )
    res_fb = adapter.ls_dir("0")
    assert res_fb["code"] == 0
    assert [it["file_name"] for it in res_fb["data"]["list"]] == ["V3Fallback.mkv"]


def test_baidu_divided_listall_guard_grouping_and_fail_closed_fallback(tmp_path, monkeypatch):
    from app.extensions.adapters.baidu_adapter import BaiduAdapter
    from app.services.lsdir_engine.baidu_fast import scan_baidu_divided_listall

    engine, SessionCls = _make_isolated_db(tmp_path)
    with SessionCls() as db:
        acc = DriveAccount(name="bd_1", drive_type="baidu", cookie="BDUSS=x; STOKEN=y", enabled=True, runtime_status="active")
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)

    # 1) 适配器根目录 listall 护栏
    real_bd = BaiduAdapter(cookie="BDUSS=x; STOKEN=y", no_login=True)
    root_guard = real_bd.list_subtree_listall("/")
    assert root_guard["code"] != 0 and "禁止" in root_guard["message"]

    # 2) 二级目录分治 + 分组落库 + 超页子树 Fail-Closed 回退 BFS
    class _FakeBaiduAdapter:
        def ls_dir(self, pdir_fid: str, max_items: int = 0):
            if pdir_fid == "/video":
                return {"code": 0, "data": {"list": [{"fid": "/video/Movies", "path": "/video/Movies", "file_name": "Movies", "dir": True}]}}
            if pdir_fid == "/video/Movies":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "/video/Movies/2026", "path": "/video/Movies/2026", "file_name": "2026", "dir": True},
                            {"fid": "/video/Movies/Huge", "path": "/video/Movies/Huge", "file_name": "Huge", "dir": True},
                        ]
                    },
                }
            return {"code": 0, "data": {"list": []}}

        def list_subtree_listall(self, remote_path: str, *, max_pages: int = 100):
            if remote_path == "/video/Movies/2026":
                return {
                    "code": 0,
                    "truncated": False,
                    "data": {
                        "list": [
                            {"fid": "/video/Movies/2026/EmptyDir", "path": "/video/Movies/2026/EmptyDir", "file_name": "EmptyDir", "dir": True, "size": 0},
                            {"fid": "/video/Movies/2026/A", "path": "/video/Movies/2026/A", "file_name": "A", "dir": True, "size": 0},
                            {"fid": "/video/Movies/2026/A/film.mkv", "path": "/video/Movies/2026/A/film.mkv", "file_name": "film.mkv", "dir": False, "size": 999},
                        ]
                    },
                }
            # Huge 子树触及页数上限 -> Fail-Closed
            return {"code": 1, "truncated": True, "message": "page cap reached", "data": {"list": []}}

    res = scan_baidu_divided_listall(
        _FakeBaiduAdapter(),
        account_id=acc_id,
        base_path="/video",
        session_factory=SessionCls,
    )
    assert res["ok"] is True
    assert res["fallback_subtrees"] == ["/video/Movies/Huge"]
    with SessionCls() as db:
        rows = {
            r.full_path: r
            for r in db.execute(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc_id)).scalars().all()
        }
        assert "/video/Movies/2026/A/film.mkv" in rows
        assert rows["/video/Movies/2026/A/film.mkv"].fid == "/video/Movies/2026/A/film.mkv"
        assert rows["/video/Movies/2026/EmptyDir"].is_dir is True

    engine.dispose()


# ---------------------------------------------------------------------------
#  Pillar 4: .strm ?fid= / ?pc= Anchor + /dl2/ O(1) Zero-DB-Lookup Play
# ---------------------------------------------------------------------------


def test_strm_embed_fid_anchor_generation_and_o1_dl2_resolve(tmp_path, monkeypatch):
    from app.services import dl2_redirect, dl302_settings, dl302_strm

    engine, SessionCls = _make_isolated_db(tmp_path)
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()

    with SessionCls() as db:
        # 1) 配置持久化校验
        dl302_settings.update_dl302_setting(
            db,
            payload={
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "account",
                "strm_prefix_url": "http://127.0.0.1:5116",
                "strm_embed_fid_anchor": True,
                "dl2_url_token": "tok_secure_1234",
            },
        )
        db.commit()
        cfg = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
        assert cfg["strm_embed_fid_anchor"] is True

        acc_115 = DriveAccount(
            name="115_a",
            drive_type="115",
            cookie="UID=1; CID=2; SEID=3",
            config_json=json.dumps({"cookie": "UID=1; CID=2; SEID=3", "strm_scan_path": "/video"}),
            enabled=True,
            runtime_status="active",
        )
        acc_bd = DriveAccount(
            name="bd_a",
            drive_type="baidu",
            cookie="BDUSS=x; STOKEN=y",
            config_json=json.dumps({"cookie": "BDUSS=x; STOKEN=y", "strm_scan_path": "/video"}),
            enabled=True,
            runtime_status="active",
        )
        db.add_all([acc_115, acc_bd])
        db.flush()

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=int(acc_115.id),
                    drive_type="115",
                    parent_fid="10",
                    fid="556677",
                    pick_code="pc556677",
                    full_path="/video/Movie.mkv",
                    name="Movie.mkv",
                    is_dir=False,
                    size=2048,
                    scanned_at=now,
                ),
                DriveAccountLsdirCache(
                    account_id=int(acc_bd.id),
                    drive_type="baidu",
                    parent_fid="/video",
                    fid="/video/BdMovie.mkv",
                    full_path="/video/BdMovie.mkv",
                    name="BdMovie.mkv",
                    is_dir=False,
                    size=2048,
                    scanned_at=now,
                ),
            ]
        )
        db.commit()

        # 2) STRM URL 生成：115 附带 token + fid + pc + aid + sz + sig（防 IDOR 签名锚点）；百度跳过 fid 锚点
        tree, _, _ = dl302_strm.build_independent_strm_tree(db, [acc_115], "http://127.0.0.1:5116", cfg)
        strm_url = tree["115_a/Movie.strm"]
        qs = parse_qs(urlsplit(strm_url).query)
        assert qs["token"] == ["tok_secure_1234"]
        assert qs["fid"] == ["556677"]
        assert qs["pc"] == ["pc556677"]
        assert qs["aid"] == [str(acc_115.id)]
        assert qs["sz"] == ["2048"]
        assert len(qs["sig"][0]) >= 16

        bd_url = dl302_strm._append_strm_anchor_params(
            "http://127.0.0.1:5116/dl2/baidu/BdMovie.mkv?token=t",
            drive_type="baidu",
            fid="/video/BdMovie.mkv",
        )
        assert "fid=" not in bd_url

        # 3) /dl2/ O(1) 零查 lsdir_cache 秒播验证（携带合法 HMAC 签名锚点）
        db_lookup_calls = 0
        orig_lookup = dl2_redirect._lookup_cached_meta_full

        def _counting_lookup(*args, **kwargs):
            nonlocal db_lookup_calls
            db_lookup_calls += 1
            return orig_lookup(*args, **kwargs)

        monkeypatch.setattr(dl2_redirect, "_lookup_cached_meta_full", _counting_lookup)

        class _FakePlayAdapter:
            is_active = True

            def __init__(self):
                self.direct_calls: list[tuple[str, str]] = []

            def get_download_url_by_fid(self, file_id: str, user_agent: str = "", *, pickcode: str = "") -> str:
                self.direct_calls.append((file_id, pickcode))
                if file_id == "stale_fid":
                    raise RuntimeError("file not found for stale fid")
                return f"https://cdn115.example/play/{file_id}/{pickcode}"

        fake_adapter = _FakePlayAdapter()
        monkeypatch.setattr(dl2_redirect, "_get_or_init_adapter", lambda *a, **kw: fake_adapter)

        link, cache_state, _r_ms, _h_ms = dl2_redirect.resolve_for_redirect(
            db,
            "115",
            "Movie.mkv",
            user_agent="Infuse/7",
            hint_fid=qs["fid"][0],
            hint_pick_code=qs["pc"][0],
            hint_account_id=int(qs["aid"][0]),
            hint_size=int(qs["sz"][0]),
            hint_sig=qs["sig"][0],
        )
        assert link.url == "https://cdn115.example/play/556677/pc556677"
        assert db_lookup_calls == 0  # O(1) 零查 lsdir_cache！
        assert fake_adapter.direct_calls == [("556677", "pc556677")]

        # 4) 合法签名的过期锚点失效时，自动回退 DB 缓存最新 fid 兜底成功
        from app.services.dl2_redirect_parts.primitives import sign_dl2_anchor

        stale_sig = sign_dl2_anchor(
            drive_key="115",
            clean_path="Movie.mkv",
            fid="stale_fid",
            pick_code="stale_pc",
            account_id=int(acc_115.id),
            file_size=2048,
            url_token="tok_secure_1234",
        )
        dl2_redirect.dl2_link_cache.clear()
        link2, _, _, _ = dl2_redirect.resolve_for_redirect(
            db,
            "115",
            "Movie.mkv",
            user_agent="Infuse/7",
            nocache=True,
            hint_fid="stale_fid",
            hint_pick_code="stale_pc",
            hint_account_id=int(acc_115.id),
            hint_size=2048,
            hint_sig=stale_sig,
        )
        assert link2.url == "https://cdn115.example/play/556677/pc556677"
        assert db_lookup_calls >= 1

    engine.dispose()
