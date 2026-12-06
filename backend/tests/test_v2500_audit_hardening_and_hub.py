"""v2.50.0 全域审计加固 + 统一云盘变更与缓存调度中枢 永久回归测试套件。

覆盖 14 个对抗性 PoC（全部逆向断言已根治）与 P1 统一中枢 / 声明式导入导出 / 诊断遥测：
- PoC-01 (B-01/B-02): ?fid= 无签名/篡改签名拒绝直通 + 签名锚点缓存键含 fid 隔离
- PoC-02 (B-03): 115 纯 OpenAPI 账号不泄露 open_* 至 Cookie、probe 不崩且不污染 config_json
- PoC-03 (B-04): 百度/115 高速扫盘严禁误删 excluded_subtrees 静态归档子树
- PoC-04 (B-05): Cloud115Adapter._openapi_request 与 AliyunAdapter.search_recent_files 无 AttributeError
- PoC-05 (B-06/B-08): Emby/Jellyfin 精确路径替换杜绝 /vol1/strm/strm 双拼 + 严禁折叠/删除 /strm 根
- PoC-06 (M-02): UTF-8 >240B 截断保留 .strm/.chs.ass/.nfo 扩展名与同 stem 哈希前缀
- PoC-07 (B-09): 本地与云盘 mtime_prune 仅剪枝叶子目录，绝不漏扫二级嵌套子目录
- PoC-08 (B-10): 115 生活事件父子重叠 hit_targets 去重无 IntegrityError
- PoC-09 (M-01/M-16): 本地增量扫描拦截 ../tv2 路径越界与 BDMV 蓝光原盘绕过
- PoC-10 (B-11): Telegram 个人号 monitored=0 拒绝回退全量私聊、scope=all 过滤 1:1 User 私聊
- PoC-11 (B-12): lsdir_cache 子树 SQL LIKE 转义 _ / % 绝不误删兄弟目录
- PoC-12 (B-13): 115 延迟补齐保留 ev_id>from_id、拒收未来/毫秒 since_ts、truncated Fail-Closed 不推进游标
- PoC-13 (B-14/M-20/M-21): 已删目录返回根面包屑判 None、瞬时故障不误删缓存、同批改名+入库走新路径、禁 parent_fid=0 兜底
- PoC-14 (B-07/M-05): Sidecar 手动 5 跳重定向校验 + 跨源剥离 Cookie/Authorization/Referer + 透传 proxies + 外层低优先级不倒挂
- Unified Change Hub & P1: notify_mutation 唤醒匹配监控源并抑制自激/离线提交源、backup_restore 覆盖 dl302_settings 与 monitor_mode 校验、diagnostics 遥测完整性
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_source import MonitorSource


def _make_db(tmp_path: Path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'v2500.db').as_posix()}")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)


# ---------------------------------------------------------------------------
# PoC-01 (B-01/B-02): ?fid= HMAC 签名锚点防 IDOR + 缓存键含 fid 防投毒
# ---------------------------------------------------------------------------
def test_poc01_signed_anchor_blocks_idor_and_cache_poison(tmp_path: Path, monkeypatch):
    from app.services import dl2_redirect
    from app.services.dl2_redirect_parts.primitives import sign_dl2_anchor
    from app.services.dl302_settings import get_or_create_dl302_setting

    engine, SessionLocal = _make_db(tmp_path)
    try:
        with SessionLocal() as db:
            get_or_create_dl302_setting(db)
            acc = DriveAccount(
                name="c189_poc01",
                drive_type="cloud189",
                enabled=True,
                cookie="dummy=1",
                config_json=json.dumps({"strm_scan_path": "/Movies", "lsdir_cache_path": "/Movies"}),
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc_id,
                    drive_type="cloud189",
                    parent_fid="0",
                    fid="REAL_PUBLIC_FID",
                    full_path="/Movies/Public.mkv",
                    name="Public.mkv",
                    is_dir=False,
                    size=4096,
                )
            )
            db.commit()

        dl2_redirect.dl2_link_cache.clear()
        dl2_redirect.dl2_adapter_cache.clear()

        class Fake189Adapter:
            is_active = True

            def get_download_url_by_fid(self, fid, file_size=0, **kwargs):
                return f"https://cdn.example.invalid/download/{fid}?sz={file_size}"

        monkeypatch.setattr(dl2_redirect, "_get_or_init_189_adapter", lambda *a, **kw: Fake189Adapter())
        monkeypatch.setattr(
            dl2_redirect,
            "_resolve_189_final_cdn_url",
            lambda u, **kw: (u, 1.0, 200),
        )

        with SessionLocal() as db:
            from app.services.dl302_settings import load_dl302_config

            dl_cfg = load_dl302_config(get_or_create_dl302_setting(db))
            url_tok = dl_cfg.get("dl2_url_token")
            # 1) 攻击者伪造未签名或篡改签名的 ?fid=PRIVATE_TAX_FID -> 必须忽略伪造 fid，走路径查库返回 REAL_PUBLIC_FID
            link_forged, *_ = dl2_redirect.resolve_for_redirect(
                db,
                "189",
                "Movies/Public.mkv",
                hint_fid="PRIVATE_TAX_FID",
                hint_sig="00000000000000000000",
            )
            assert "PRIVATE_TAX_FID" not in link_forged.url
            assert "REAL_PUBLIC_FID" in link_forged.url

            # 2) 合法签名锚点按 fid 隔离缓存，绝不跨 fid 互相投毒
            sig_a = sign_dl2_anchor(
                drive_key="189",
                clean_path="Movies/Public.mkv",
                fid="FID_VERSION_A",
                account_id=acc_id,
                file_size=4096,
                url_token=url_tok,
            )
            sig_b = sign_dl2_anchor(
                drive_key="189",
                clean_path="Movies/Public.mkv",
                fid="FID_VERSION_B",
                account_id=acc_id,
                file_size=4096,
                url_token=url_tok,
            )
            link_a, *_ = dl2_redirect.resolve_for_redirect(
                db,
                "189",
                "Movies/Public.mkv",
                hint_fid="FID_VERSION_A",
                hint_account_id=acc_id,
                hint_size=4096,
                hint_sig=sig_a,
            )
            link_b, hit_b, *_ = dl2_redirect.resolve_for_redirect(
                db,
                "189",
                "Movies/Public.mkv",
                hint_fid="FID_VERSION_B",
                hint_account_id=acc_id,
                hint_size=4096,
                hint_sig=sig_b,
            )
            assert "FID_VERSION_A" in link_a.url
            assert "FID_VERSION_B" in link_b.url
            assert hit_b == "miss"
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-02 (B-03): 115 纯 OpenAPI 账号 Cookie 隔离、probe 正常且不污染 config_json
# ---------------------------------------------------------------------------
def test_poc02_115_openapi_only_isolated_and_probe_clean(tmp_path: Path):
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.services.drive_accounts import probe_drive_account

    engine, SessionLocal = _make_db(tmp_path)
    try:
        serialized = Cloud115Adapter.serialize_config(
            {"cookie": "", "open_access_token": "OAT_SECRET_123", "open_refresh_token": "ORT_SECRET_456"}
        )
        with SessionLocal() as db:
            acc = DriveAccount(
                name="p115_open_only",
                drive_type="115",
                enabled=True,
                cookie=serialized,
                config_json=json.dumps(
                    {"cookie": "", "open_access_token": "OAT_SECRET_123", "open_refresh_token": "ORT_SECRET_456"}
                ),
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)

        leaked_cookie_headers: list[str] = []

        def fake_request(self, session, method, url, **kwargs):
            cookies_dict = session.cookies.get_dict()
            for k in ("open_refresh_token", "open_access_token", "open_client_id", "open_client_secret"):
                if k in cookies_dict:
                    leaked_cookie_headers.append(f"{url} -> {k}")
            resp = MagicMock()
            resp.status_code = 200
            if "open/user/info" in url:
                resp.json.return_value = {
                    "state": True,
                    "data": {
                        "user_id": "10086",
                        "user_name": "Open115User",
                        "rt_space_info": {
                            "all_total": {"size": 1000000},
                            "all_use": {"size": 250000},
                        },
                    },
                }
            elif "open/ufile/files" in url:
                resp.json.return_value = {"state": True, "data": [], "count": 0}
            else:
                resp.json.return_value = {"state": False, "error": "no web cookie"}
            return resp

        with patch.object(Cloud115Adapter, "_request", fake_request), \
             patch("app.services.drive_accounts.SessionLocal", SessionLocal):
            with SessionLocal() as db:
                res = probe_drive_account(db, acc_id)
                acc_after = db.get(DriveAccount, acc_id)
                cfg_after = json.loads(acc_after.config_json or "{}")

        assert leaked_cookie_headers == []
        assert res.runtime_status == "active"
        assert acc_after.runtime_status == "active"
        assert "open_access_token=" not in str(cfg_after.get("cookie") or "")
        assert cfg_after.get("open_access_token") == "OAT_SECRET_123"
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-03 (B-04): 百度高速 listall 严禁误删 excluded_subtrees 静态归档缓存
# ---------------------------------------------------------------------------
def test_poc03_baidu_fast_preserves_excluded_subtrees(tmp_path: Path):
    from app.services.lsdir_engine.baidu_fast import scan_baidu_divided_listall

    engine, SessionLocal = _make_db(tmp_path)
    try:
        with SessionLocal() as db:
            acc = DriveAccount(name="bd_poc03", drive_type="baidu", enabled=True, cookie="BDUSS=x")
            db.add(acc)
            db.commit()
            db.refresh(acc)
            acc_id = int(acc.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc_id, fid="/Media", parent_fid="/", name="Media", full_path="/Media", is_dir=True, size=0
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_id, fid="/Media/Movies", parent_fid="/Media", name="Movies", full_path="/Media/Movies", is_dir=True, size=0
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_id, fid="/Media/Movies/Action", parent_fid="/Media/Movies", name="Action", full_path="/Media/Movies/Action", is_dir=True, size=0
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_id, fid="/Media/Movies/Action/Static", parent_fid="/Media/Movies/Action", name="Static", full_path="/Media/Movies/Action/Static", is_dir=True, size=0
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_id,
                        fid="/Media/Movies/Action/Static/Old.mkv",
                        parent_fid="/Media/Movies/Action/Static",
                        name="Old.mkv",
                        full_path="/Media/Movies/Action/Static/Old.mkv",
                        is_dir=False,
                        size=1000,
                    ),
                ]
            )
            db.commit()

        class FakeBaidu:
            def ls_dir(self, path, **kw):
                if path == "/Media":
                    return {"code": 0, "data": {"list": [{"fid": "/Media/Movies", "file_name": "Movies", "dir": True, "file": False, "size": 0}]}}
                if path == "/Media/Movies":
                    return {"code": 0, "data": {"list": [{"fid": "/Media/Movies/Action", "file_name": "Action", "dir": True, "file": False, "size": 0}]}}
                return {"code": 0, "data": {"list": []}}

            def list_subtree_listall(self, path, **kw):
                if path == "/Media/Movies/Action":
                    return {
                        "code": 0,
                        "truncated": False,
                        "data": {
                            "list": [
                                {"fid": "/Media/Movies/Action/Static", "file_name": "Static", "dir": True, "file": False, "size": 0},
                                {"fid": "/Media/Movies/Action/Static/Old.mkv", "file_name": "Old.mkv", "dir": False, "file": True, "size": 1000},
                                {"fid": "/Media/Movies/Action/New.mkv", "file_name": "New.mkv", "dir": False, "file": True, "size": 500},
                            ]
                        },
                    }
                return {"code": 0, "truncated": False, "data": {"list": []}}

        scan_baidu_divided_listall(
            FakeBaidu(),
            account_id=acc_id,
            base_path="/Media",
            excluded_subtrees=("/Media/Movies/Action/Static",),
            session_factory=SessionLocal,
        )

        with SessionLocal() as db:
            rows = set(
                db.scalars(
                    select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == acc_id)
                ).all()
            )
        assert "/Media/Movies/Action/Static" in rows
        assert "/Media/Movies/Action/Static/Old.mkv" in rows
        assert "/Media/Movies/Action/New.mkv" in rows
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-04 (B-05): Cloud115Adapter._openapi_request 与 AliyunAdapter.search_recent_files
# ---------------------------------------------------------------------------
def test_poc04_115_and_aliyun_openapi_methods_work():
    from app.extensions.adapters.aliyun_adapter import AliyunAdapter
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter

    c115 = Cloud115Adapter(config={"cookie": "", "open_access_token": "tok"})
    fake_115_resp = MagicMock()
    fake_115_resp.status_code = 200
    fake_115_resp.json.return_value = {
        "state": True,
        "count": 1,
        "data": [{"fid": "f1", "pid": "0", "fn": "Demo.mkv", "fc": "1", "fs": 123, "pc": "pc1"}],
    }
    with patch.object(Cloud115Adapter, "_request", return_value=fake_115_resp):
        res_115 = c115.list_subtree_files_flat("0", max_pages=1)
    assert res_115["code"] == 0
    assert len(res_115["data"]["list"]) == 1

    ali = AliyunAdapter(config={"refresh_token": "rt", "open_access_token": "tok"})
    ali._token = SimpleNamespace(access_token="tok", default_drive_id="drv_123", resource_drive_id="", expires_at=time.time() + 3600)
    fake_ali_resp = MagicMock()
    fake_ali_resp.status_code = 200
    fake_ali_resp.json.return_value = {"items": [{"file_id": "af1", "name": "Ali.mkv", "type": "file"}], "next_marker": ""}
    with patch.object(ali, "_ensure_token_valid", return_value=True), \
         patch.object(ali, "_request_with_retry", return_value=fake_ali_resp):
        res_ali = ali.search_recent_files("2026-12-06T00:00:00Z", limit=10)
    assert res_ali["ok"] is True
    assert len(res_ali["items"]) == 1


# ---------------------------------------------------------------------------
# PoC-05 (B-06/B-08): Emby/Jellyfin 精确路径映射 + 严禁折叠/删除 /strm 根
# ---------------------------------------------------------------------------
def test_poc05_emby_mapping_and_root_delete_guard():
    from app.services.dl302_strm_parts.media_refresh import collapse_dirty_dirs
    from app.services.media_post.refresh import apply_strm_path_mapping

    # 1) 精确替换 strm_root_dir 杜绝 /vol1/strm/strm 双拼
    mapped = apply_strm_path_mapping(
        "/strm/115/Movies/Dune",
        strm_root_dir="/strm",
        path_prefix="/vol1/strm",
    )
    assert mapped == "/vol1/strm/115/Movies/Dune"

    # 2) 显式多行映射表优先命中
    mapped_custom = apply_strm_path_mapping(
        "/strm/115/Movies/Dune",
        strm_root_dir="/strm",
        path_prefix="/ignored",
        strm_path_map="/strm/115 => /media/cloud115\n/strm => /media/other",
    )
    assert mapped_custom == "/media/cloud115/Movies/Dune"

    # 3) collapse_dirty_dirs 绝不折叠为 /strm 根路径（无论 "." 或 31 个顶层目录）
    assert "/strm" not in collapse_dirty_dirs("/strm", ["."], max_dirs=30)
    top31 = [f"Movie_{i:02d}" for i in range(31)]
    collapsed = collapse_dirty_dirs("/strm", top31, max_dirs=30)
    assert "/strm" not in collapsed
    assert len(collapsed) == 31


# ---------------------------------------------------------------------------
# PoC-06 (M-02): UTF-8 >240B 截断保留 .strm/.chs.ass/.nfo 扩展名与相同哈希 stem
# ---------------------------------------------------------------------------
def test_poc06_utf8_sidecar_truncation_preserves_ext_and_stem():
    from app.services.dl302_strm import _safe_strm_path_parts

    long_stem = "中文超长影视作品标题" * 10  # 300 UTF-8 bytes
    strm_name = _safe_strm_path_parts(["Movie", f"{long_stem}.strm"])[-1]
    ass_name = _safe_strm_path_parts(["Movie", f"{long_stem}.chs.ass"])[-1]
    nfo_name = _safe_strm_path_parts(["Movie", f"{long_stem}.nfo"])[-1]

    assert strm_name.endswith(".strm")
    assert ass_name.endswith(".chs.ass")
    assert nfo_name.endswith(".nfo")
    assert len(strm_name.encode("utf-8")) <= 240
    assert len(ass_name.encode("utf-8")) <= 240
    assert len(nfo_name.encode("utf-8")) <= 240
    # 同作品视频与字幕/NFO 共享一致截断 stem，Emby/Infuse 可精准挂靠
    assert ass_name[:-len(".chs.ass")] == strm_name[:-len(".strm")]
    assert nfo_name[:-len(".nfo")] == strm_name[:-len(".strm")]


# ---------------------------------------------------------------------------
# PoC-07 (B-09): mtime_prune 仅剪枝叶子目录，2 层嵌套新文件绝不漏扫
# ---------------------------------------------------------------------------
def test_poc07_mtime_prune_leaf_only_in_local_and_lsdir(tmp_path: Path):
    from app.services.lsdir_engine.mtime_prune import select_prunable_child_paths, snapshot_existing_child_dir_mtimes
    from app.services.monitor_organize.scanner import (
        BLURAY_DVD_DISC_DIRS,
        ScannedFile,
        _join_rel,
        _mtime_text,
        is_video_name,
    )
    from app.services.monitor_organize.strategy_scanners import walk_local_videos_smart

    watch_root = tmp_path / "watch"
    season_dir = watch_root / "ShowA" / "Season 01"
    season_dir.mkdir(parents=True, exist_ok=True)
    (season_dir / "E01.mkv").write_bytes(b"v1")

    r1 = walk_local_videos_smart(
        str(watch_root),
        recursive=True,
        exts=(".mkv",),
        exclude_keywords=(),
        max_dirs=100,
        max_files=100,
        dirty_rel_dirs=None,
        enable_mtime_prune=True,
        prev_dir_mtimes={},
        unsettled_rels=set(),
        is_video_name_fn=is_video_name,
        join_rel_fn=_join_rel,
        mtime_text_fn=_mtime_text,
        scanned_file_cls=ScannedFile,
        bluray_dirs=BLURAY_DVD_DISC_DIRS,
    )
    assert len(r1.files) == 1

    time.sleep(0.05)
    (season_dir / "E02.mkv").write_bytes(b"v2")
    r2 = walk_local_videos_smart(
        str(watch_root),
        recursive=True,
        exts=(".mkv",),
        exclude_keywords=(),
        max_dirs=100,
        max_files=100,
        dirty_rel_dirs=None,
        enable_mtime_prune=True,
        prev_dir_mtimes=r1.next_state_patch.get("dir_mtimes") or {},
        unsettled_rels=set(),
        is_video_name_fn=is_video_name,
        join_rel_fn=_join_rel,
        mtime_text_fn=_mtime_text,
        scanned_file_cls=ScannedFile,
        bluray_dirs=BLURAY_DVD_DISC_DIRS,
    )
    assert {f.name for f in r2.files} == {"E01.mkv", "E02.mkv"}

    # 云盘 lsdir mtime_prune：有子目录的 /TV/ShowA 严禁剪枝，仅叶子目录 /TV/Leaf 可剪枝
    engine, SessionLocal = _make_db(tmp_path)
    try:
        with SessionLocal() as db:
            acc = DriveAccount(name="c189_prune", drive_type="cloud189", enabled=True, cookie="x=1")
            db.add(acc)
            db.commit()
            aid = int(acc.id)
            ts = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=aid, fid="r0", parent_fid="0", name="TV", full_path="/TV", is_dir=True, size=0, updated_at_remote=ts),
                    DriveAccountLsdirCache(account_id=aid, fid="d_show", parent_fid="r0", name="ShowA", full_path="/TV/ShowA", is_dir=True, size=0, updated_at_remote=ts),
                    DriveAccountLsdirCache(account_id=aid, fid="d_s1", parent_fid="d_show", name="Season 01", full_path="/TV/ShowA/Season 01", is_dir=True, size=0, updated_at_remote=ts),
                    DriveAccountLsdirCache(account_id=aid, fid="d_leaf", parent_fid="r0", name="Leaf", full_path="/TV/Leaf", is_dir=True, size=0, updated_at_remote=ts),
                    DriveAccountLsdirCache(account_id=aid, fid="f_leaf", parent_fid="d_leaf", name="A.mkv", full_path="/TV/Leaf/A.mkv", is_dir=False, size=100, updated_at_remote=ts),
                ]
            )
            db.commit()
            snap = snapshot_existing_child_dir_mtimes(db, account_id=aid, parent_fids=["r0"])
            prunable = select_prunable_child_paths(
                [
                    {"fid": "d_show", "name": "ShowA", "full_path": "/TV/ShowA", "is_dir": True, "updated_at_remote": ts},
                    {"fid": "d_leaf", "name": "Leaf", "full_path": "/TV/Leaf", "is_dir": True, "updated_at_remote": ts},
                ],
                pre_snapshot=snap,
            )
        assert "/TV/ShowA" not in prunable
        assert "/TV/Leaf" in prunable
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-08 (B-10): 115 重叠父子 hit_targets 去重无 IntegrityError
# ---------------------------------------------------------------------------
def test_poc08_115_monitor_overlapping_targets_no_integrity_error(tmp_path: Path, monkeypatch):
    from app.services.monitor_organize import scanner as mon_scanner
    from app.services.monitor_organize import strategies as mon_strategies
    from app.services.monitor_organize import strategy_scanners

    monkeypatch.setattr(mon_strategies, "_state_file_path", lambda sid: tmp_path / f"strat_{sid}.json")

    engine, SessionLocal = _make_db(tmp_path)
    try:
        with SessionLocal() as db:
            acc = DriveAccount(name="p115_mon", drive_type="115", enabled=True, cookie="UID=1;CID=2;SEID=3")
            db.add(acc)
            db.commit()
            src = MonitorSource(
                name="115_src_poc08",
                source_type="account",
                account_name="p115_mon",
                dir_path="/Watch",
                recursive=True,
                enabled=True,
                monitor_mode="life_event",
            )
            db.add(src)
            db.commit()
            db.refresh(src)
            src_id = int(src.id)

        strategy_scanners.save_source_strategy_state(
            src_id,
            {
                "life_cursor_ts": int(time.time()) - 60,
                "life_cursor_id": 10,
                "last_full_reconcile_ts": int(time.time()),
                "dir_fid_to_rel": {"100": "", "200": "ShowA"},
            },
        )

        class Fake115MonAdapter:
            def list_life_behavior_events(self, **kw):
                return {
                    "ok": True,
                    "channel": "proapi",
                    "events": [
                        {"id": "11", "behavior_type": 1, "file_id": "901", "parent_id": "100", "update_time": int(time.time())},
                        {"id": "12", "behavior_type": 1, "file_id": "902", "parent_id": "200", "update_time": int(time.time())},
                    ],
                }

            def ls_dir(self, fid, **kw):
                if str(fid) == "100":
                    return {
                        "code": 0,
                        "data": {
                            "list": [
                                {"fid": "200", "file_name": "ShowA", "dir": True, "file": False},
                                {"fid": "901", "file_name": "Root.mkv", "dir": False, "file": True, "size": 100},
                            ]
                        },
                    }
                if str(fid) == "200":
                    return {
                        "code": 0,
                        "data": {
                            "list": [
                                {"fid": "902", "file_name": "Ep1.mkv", "dir": False, "file": True, "size": 200},
                            ]
                        },
                    }
                return {"code": 0, "data": {"list": []}}

        with SessionLocal() as db:
            src = db.get(MonitorSource, src_id)
            outcome = mon_scanner.scan_source(db, src, Fake115MonAdapter(), root_fid="100", trigger="schedule")
            db.commit()
        assert outcome.scanned_files == 2
        assert outcome.errors == []
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-09 (M-01/M-16): 本地扫描阻断 ../tv2 路径越界与 BDMV 原盘绕过
# ---------------------------------------------------------------------------
def test_poc09_local_traversal_and_bdmv_blocked(tmp_path: Path):
    from app.services.monitor_organize.scanner import (
        BLURAY_DVD_DISC_DIRS,
        ScannedFile,
        _join_rel,
        _mtime_text,
        is_video_name,
    )
    from app.services.monitor_organize.strategy_scanners import walk_local_videos_smart

    tv = tmp_path / "tv"
    tv2 = tmp_path / "tv2"
    (tv / "Movie" / "BDMV" / "STREAM").mkdir(parents=True, exist_ok=True)
    tv2.mkdir(parents=True, exist_ok=True)
    (tv2 / "secret.mkv").write_bytes(b"secret")
    (tv / "Movie" / "BDMV" / "STREAM" / "00001.m2ts").write_bytes(b"bdmv")

    res = walk_local_videos_smart(
        str(tv),
        recursive=True,
        exts=(".mkv", ".m2ts"),
        exclude_keywords=(),
        max_dirs=100,
        max_files=100,
        dirty_rel_dirs={"../tv2", "Movie/BDMV/STREAM"},
        enable_mtime_prune=False,
        prev_dir_mtimes={},
        unsettled_rels=set(),
        is_video_name_fn=is_video_name,
        join_rel_fn=_join_rel,
        mtime_text_fn=_mtime_text,
        scanned_file_cls=ScannedFile,
        bluray_dirs=BLURAY_DVD_DISC_DIRS,
    )
    names = [f.name for f in res.files]
    assert "secret.mkv" not in names
    assert "00001.m2ts" not in names


# ---------------------------------------------------------------------------
# PoC-10 (B-11): Telegram 个人号隐私护栏（monitored=0 拒绝 / all 过滤 1:1 私聊）
# ---------------------------------------------------------------------------
def test_poc10_tg_user_privacy_guard(tmp_path: Path):
    from app.services import telegram_user_monitor as tum

    engine, SessionLocal = _make_db(tmp_path)
    try:
        called_entities: list[object] = []

        class FakeClient:
            def iter_messages(self, entity, **kwargs):
                called_entities.append(entity)

                async def _gen():
                    # 模拟 1:1 私聊消息（chat class 名为 User）与群组消息（Channel）
                    user_chat = type("User", (), {"id": 999, "title": "PrivateFriend", "username": "friend"})()
                    group_chat = type("Channel", (), {"id": -1001, "title": "MovieChannel", "username": "movies"})()
                    msg_dm = SimpleNamespace(
                        id=1,
                        text="secret https://pan.quark.cn/s/dm123",
                        raw_text="secret https://pan.quark.cn/s/dm123",
                        date=datetime.now(timezone.utc),
                        chat=user_chat,
                        chat_id=999,
                        is_private=True,
                        is_group=False,
                        is_channel=False,
                    )
                    msg_ch = SimpleNamespace(
                        id=2,
                        text="public https://pan.quark.cn/s/ch456",
                        raw_text="public https://pan.quark.cn/s/ch456",
                        date=datetime.now(timezone.utc),
                        chat=group_chat,
                        chat_id=-1001,
                        is_private=False,
                        is_group=False,
                        is_channel=True,
                    )
                    yield msg_dm
                    yield msg_ch

                return _gen()

        def fake_run_on_active(coro_fn, timeout=22.0):
            return True, asyncio.run(coro_fn(FakeClient()))

        fake_cfg = {"api_id": 12345, "api_hash": "abc", "session_string": "sess", "monitored_chats": []}
        with patch.object(tum, "_load_raw_user_monitor_config", return_value=fake_cfg), \
             patch.object(tum.telegram_user_monitor_manager, "run_on_active_client", side_effect=fake_run_on_active):
            with SessionLocal() as db:
                # 1) monitored=0 必须拒绝，严禁调用 iter_messages(None)
                res_mon = tum.search_user_messages(db, keyword="test", scope="monitored", limit=5)
                assert res_mon["ok"] is False
                assert called_entities == []

                # 2) scope="all" 必须剔除 1:1 User 私聊，仅保留频道/群组
                res_all = tum.search_user_messages(db, keyword="test", scope="all", limit=5)
                assert res_all["ok"] is True
                urls = [item.get("shareurl") for item in res_all.get("items") or []]
                assert "https://pan.quark.cn/s/dm123" not in urls
                assert "https://pan.quark.cn/s/ch456" in urls
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-11 (B-12): SQL LIKE 转义 _ / % 绝不误删兄弟目录
# ---------------------------------------------------------------------------
def test_poc11_like_wildcard_escape_preserves_sibling(tmp_path: Path):
    from app.services.drive_account_lsdir_cache import delete_drive_account_lsdir_cache_subtree_by_path

    engine, SessionLocal = _make_db(tmp_path)
    try:
        with SessionLocal() as db:
            acc = DriveAccount(name="like_poc11", drive_type="115", enabled=True, cookie="x=1")
            db.add(acc)
            db.commit()
            aid = int(acc.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=aid, fid="d1", parent_fid="0", name="2024_Temp", full_path="/影视/2024_Temp", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=aid, fid="f1", parent_fid="d1", name="a.mkv", full_path="/影视/2024_Temp/a.mkv", is_dir=False, size=1),
                    DriveAccountLsdirCache(account_id=aid, fid="d2", parent_fid="0", name="2024-Temp", full_path="/影视/2024-Temp", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=aid, fid="f2", parent_fid="d2", name="keep.mkv", full_path="/影视/2024-Temp/keep.mkv", is_dir=False, size=1),
                ]
            )
            db.commit()
            delete_drive_account_lsdir_cache_subtree_by_path(db, account_id=aid, full_path="/影视/2024_Temp")
            db.commit()
            remaining = set(
                db.scalars(select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == aid)).all()
            )
        assert "/影视/2024_Temp/a.mkv" not in remaining
        assert "/影视/2024-Temp/keep.mkv" in remaining
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-12 (B-13): 115 延迟补齐 + 拒收毫秒 since_ts + truncated Fail-Closed
# ---------------------------------------------------------------------------
def test_poc12_115_lag_retention_since_ts_validation_and_truncated_fail_closed(tmp_path: Path, monkeypatch):
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.services.lsdir_engine import delta_115
    from app.services.lsdir_engine.delta_115 import load_115_life_cursor, sync_115_life_behavior_delta

    monkeypatch.setattr(delta_115, "_cursor_file_path", lambda aid: tmp_path / f"cursor_{aid}.json")

    # Part A: ev_id > from_id 在 180s 复制延迟窗口内保留
    c115 = Cloud115Adapter(config={"cookie": "UID=1;CID=2;SEID=3"})
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "state": True,
        "data": {
            "count": 1,
            "list": [
                {"id": "9001", "type": 1, "file_id": "f9001", "parent_id": "0", "file_name": "lag.mkv", "update_time": 1998}
            ],
        },
    }
    with patch.object(Cloud115Adapter, "_request", return_value=fake_resp):
        res = c115.list_life_behavior_events(begin_time=2000, end_time=0, from_id=9000, max_pages=1)
    assert res["ok"] is True
    assert len(res["events"]) == 1
    assert res["events"][0]["file_name"] == "lag.mkv"

    # Part B & C: 毫秒/未来 since_ts 抛 400；truncated=True 时绝不推进游标
    engine, SessionLocal = _make_db(tmp_path)
    try:
        with SessionLocal() as db:
            acc = DriveAccount(name="p115_poc12", drive_type="115", enabled=True, cookie="UID=1;CID=2;SEID=3")
            db.add(acc)
            db.commit()
            aid = int(acc.id)

        class FakeTruncAdapter:
            def ensure_life_calendar_enabled(self):
                return {"ok": True}

            def list_life_behavior_events(self, **kw):
                return {"ok": True, "channel": "proapi", "events": [], "truncated": True, "max_time": int(time.time())}

        with SessionLocal() as db:
            with pytest.raises(ApiError) as ei:
                sync_115_life_behavior_delta(
                    db, aid, adapter=FakeTruncAdapter(), since_ts=1796500000000, trigger_strm=False
                )
            assert ei.value.http_status == 400

            base_ts = int(time.time()) - 120
            res_trunc = sync_115_life_behavior_delta(
                db, aid, adapter=FakeTruncAdapter(), since_ts=base_ts, trigger_strm=False
            )
            assert res_trunc["ok"] is False
            assert res_trunc["truncated"] is True
            assert res_trunc["cursor_ts"] == base_ts
            cur = load_115_life_cursor(aid)
            assert int(cur.get("last_event_ts") or 0) != res_trunc.get("max_time", -1)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-13 (B-14/M-20/M-21): 已删目录判 None、瞬时故障不误删、同批改名+入库走新路径
# ---------------------------------------------------------------------------
def test_poc13_115_move_safe_and_intrabatch_rename_cache(tmp_path: Path, monkeypatch):
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.services.lsdir_engine import delta_115
    from app.services.lsdir_engine.delta_115 import sync_115_life_behavior_delta

    monkeypatch.setattr(delta_115, "_cursor_file_path", lambda aid: tmp_path / f"cursor_{aid}.json")

    # Part A: get_dir_path_by_cid 对已删非根目录返回根面包屑 -> 必须判 None（防根路径劫持）
    c115 = Cloud115Adapter(config={"cookie": "UID=1;CID=2;SEID=3"})
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"state": True, "path": [{"cid": 0, "name": "根目录"}]}
    with patch.object(Cloud115Adapter, "_request", return_value=resp):
        assert c115.get_dir_path_by_cid("99999") is None

    # Part B & C: 移动事件反查瞬时故障不误删 /电影/Dune.mkv；同批改名目录 + 上传子文件落到新路径
    engine, SessionLocal = _make_db(tmp_path)
    try:
        with SessionLocal() as db:
            acc = DriveAccount(
                name="p115_poc13",
                drive_type="115",
                enabled=True,
                cookie="UID=1;CID=2;SEID=3",
                config_json=json.dumps({"lsdir_cache_path": "/电影,/老剧,/新剧"}),
            )
            db.add(acc)
            db.commit()
            aid = int(acc.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(account_id=aid, fid="d_mov", parent_fid="0", name="电影", full_path="/电影", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=aid, fid="f_mov", parent_fid="d_mov", name="Dune.mkv", full_path="/电影/Dune.mkv", is_dir=False, size=999),
                    DriveAccountLsdirCache(account_id=aid, fid="d_old", parent_fid="0", name="老剧", full_path="/老剧", is_dir=True, size=0),
                    DriveAccountLsdirCache(account_id=aid, fid="d_s1", parent_fid="d_old", name="Season 1", full_path="/老剧/Season 1", is_dir=True, size=0),
                ]
            )
            db.commit()

        class FakeDeltaAdapter:
            def ensure_life_calendar_enabled(self):
                return {"ok": True}

            def get_dir_path_by_cid(self, cid):
                return None  # 瞬时网络失败

            def list_life_behavior_events(self, **kw):
                now = int(time.time())
                return {
                    "ok": True,
                    "channel": "proapi",
                    "events": [
                        {"id": 203, "behavior_type": 1, "file_id": "f_e02", "parent_id": "d_s1", "file_name": "E02.mkv", "file_size": 500, "pick_code": "pc_e02", "sha1": "abc", "is_dir": False, "update_time": now},
                        {"id": 202, "behavior_type": 20, "file_id": "d_old", "parent_id": "0", "file_name": "新剧", "is_dir": True, "update_time": now - 1},
                        {"id": 201, "behavior_type": 6, "file_id": "d_mov", "parent_id": "d_uncached", "file_name": "电影", "is_dir": True, "update_time": now - 2},
                        # 同步范围外的根级私密目录：绝不能因 parent_fid == "0" 被误拉入缓存
                        {"id": 200, "behavior_type": 1, "file_id": "f_priv", "parent_id": "0", "file_name": "PrivateTax.pdf", "file_size": 10, "is_dir": False, "update_time": now - 3},
                    ],
                }

        with SessionLocal() as db:
            res = sync_115_life_behavior_delta(
                db, aid, adapter=FakeDeltaAdapter(), since_ts=int(time.time()) - 100, trigger_strm=False
            )
            paths = set(
                db.scalars(select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == aid)).all()
            )
        assert "/电影/Dune.mkv" in paths
        assert "/新剧/Season 1/E02.mkv" in paths
        assert "/老剧/Season 1/E02.mkv" not in paths
        assert "/PrivateTax.pdf" not in paths
        assert res["unresolved_dirs"] >= 1
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# PoC-14 (B-07/M-05): Sidecar 手动重定向校验、跨源剥离凭据、代理与优先级守恒
# ---------------------------------------------------------------------------
def test_poc14_sidecar_manual_redirect_strip_headers_and_priority_preserved(tmp_path: Path):
    from app.extensions.runtime.drive_op import (
        PRIORITY_BACKGROUND,
        drive_op_priority,
        get_current_drive_priority,
    )
    from app.services import dl2_redirect
    from app.services.dl302_strm_parts import sidecar_mirror

    calls: list[tuple[str, dict]] = []

    class FakeResp:
        def __init__(self, status_code: int, headers: dict, body: bytes = b""):
            self.status_code = status_code
            self.headers = headers
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def iter_content(self, chunk_size=32768):
            if self._body:
                yield self._body

    def fake_get(url, **kwargs):
        calls.append((url, dict(kwargs)))
        if "pan.quark.cn" in url:
            return FakeResp(302, {"Location": "https://other-cdn.example.net/sub.ass"})
        return FakeResp(200, {"Content-Length": "4"}, b"sub1")

    fake_link = SimpleNamespace(
        url="https://pan.quark.cn/download/sub.ass",
        upstream_headers=(
            ("Cookie", "QUARK_SECRET=abc"),
            ("Authorization", "Bearer topsecret"),
            ("Referer", "https://pan.quark.cn/"),
        ),
    )
    out_file = tmp_path / "sidecar" / "sub.ass"

    engine, SessionLocal = _make_db(tmp_path)
    try:
        with patch.object(dl2_redirect, "resolve_for_redirect", return_value=(fake_link, "miss", 1.0, 0.0)), \
             patch.object(sidecar_mirror, "validate_outbound_url", return_value=None) as val_mock, \
             patch.object(sidecar_mirror.requests, "get", side_effect=fake_get):
            with SessionLocal() as db:
                nbytes = sidecar_mirror._default_download_sidecar(
                    db,
                    drive_key="quark",
                    url_path="/Movies/sub.ass",
                    fid="f1",
                    pick_code="",
                    target_path=out_file,
                    max_bytes=1024,
                )
        assert nbytes == 4
        assert len(calls) == 2
        assert val_mock.call_count >= 2  # 每跳均调用 validate_outbound_url
        # 1) 两跳均禁用自动重定向并透传 proxies
        assert calls[0][1]["allow_redirects"] is False
        assert calls[1][1]["allow_redirects"] is False
        assert "proxies" in calls[0][1]
        # 2) 跨源第 2 跳必须彻底剥离 Cookie / Authorization / Referer
        hop2_headers = {k.lower(): v for k, v in (calls[1][1].get("headers") or {}).items()}
        assert "cookie" not in hop2_headers
        assert "authorization" not in hop2_headers
        assert "referer" not in hop2_headers

        # 3) 外层 PRIORITY_BACKGROUND 进入 dl2_redirect.resolve_for_redirect 绝不被抬升为 PLAYBACK
        observed_prios: list[int] = []

        class FakeAdapterPrio:
            is_active = True

            def get_download_url_by_fid(self, fid, **kw):
                observed_prios.append(get_current_drive_priority())
                return "https://cdn.example.invalid/x"

        with SessionLocal() as db:
            acc = DriveAccount(
                name="c189_prio",
                drive_type="cloud189",
                enabled=True,
                cookie="x=1",
                config_json=json.dumps({"strm_scan_path": "/Movies", "lsdir_cache_path": "/Movies"}),
            )
            db.add(acc)
            db.commit()

        dl2_redirect.dl2_link_cache.clear()
        dl2_redirect.dl2_adapter_cache.clear()
        with patch.object(dl2_redirect, "_get_or_init_189_adapter", return_value=FakeAdapterPrio()), \
             patch.object(dl2_redirect, "_resolve_189_final_cdn_url", side_effect=lambda u, **kw: (u, 1.0, 200)):
            with SessionLocal() as db:
                with drive_op_priority(PRIORITY_BACKGROUND):
                    dl2_redirect.resolve_for_redirect(
                        db,
                        "189",
                        "Movies/sub.ass",
                        hint_fid="f_prio",
                        hint_trusted=True,
                    )
        assert observed_prios == [PRIORITY_BACKGROUND]
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Unified Cloud Change & Freshness Hub + Declarative Backup + Diagnostics
# ---------------------------------------------------------------------------
def test_unified_change_hub_wakeup_and_declarative_backup(tmp_path: Path):
    from app.services import backup_restore
    from app.services.cache_freshness_coordinator import notify_mutation, snapshot_coordinator_stats
    from app.services.dl302_settings import get_or_create_dl302_setting

    engine, SessionLocal = _make_db(tmp_path)
    try:
        # 1) 统一变更协调中枢：写路径唤醒监控源，但 offline_download:submit 与 monitor_organize 自激源被抑制
        woken: list[tuple[str, list[str], str]] = []

        def fake_internal_hook(*, account_name, affected_paths, source="", debounce_seconds=None):
            woken.append((str(account_name), list(affected_paths), str(source)))
            return [1]

        with patch("app.services.monitor_organize.internal_hook.on_drive_mutation", side_effect=fake_internal_hook):
            notify_mutation(
                {"id": 99, "name": "acc_hub", "drive_type": "115"},
                ["/影视/Movies"],
                write_through_done=True,
                invalidate_adapter_cache=False,
                source="transfer_task",
                wake_monitor=True,
            )
            notify_mutation(
                {"id": 99, "name": "acc_hub", "drive_type": "115"},
                ["/影视/Movies"],
                write_through_done=True,
                invalidate_adapter_cache=False,
                source="offline_download:submit",
                wake_monitor=False,
            )

        assert len(woken) == 1
        assert woken[0][0] == "acc_hub"
        assert woken[0][2] == "transfer_task"

        stats = snapshot_coordinator_stats()
        assert "change_events_emitted" in stats
        assert "monitor_wakeups" in stats
        assert "local_watcher" in stats
        assert "internal_hook" in stats
        assert "sidecar_mirror" in stats

        # 2) 声明式导出/导入覆盖 dl302_settings（含 dl2_url_token 脱敏与保留）、media_targets.extra_config_json 与 monitor_mode 校验
        from app.services.dl302_settings import load_dl302_config, update_dl302_setting

        with SessionLocal() as db:
            update_dl302_setting(
                db,
                payload={
                    "dl2_url_token": "SECRET_PLAY_TOKEN_XYZ",
                    "strm_embed_fid_anchor": True,
                    "strm_mirror_sidecars": True,
                },
            )
            db.add(
                ExternalMediaTarget(
                    name="EmbyMain",
                    kind="emby",
                    url="http://emby.local:8096",
                    token="EMBY_TOK",
                    path_prefix="/media",
                    extra_config_json=json.dumps({"strm_path_map": "/strm => /media"}),
                    enabled=True,
                )
            )
            db.add(
                MonitorSource(
                    name="SrcOne",
                    source_type="account",
                    account_name="acc_hub",
                    dir_path="/Watch",
                    monitor_mode="auto",
                    enabled=True,
                )
            )
            db.commit()

            exported = backup_restore.export_declarative_config(db, include_secrets=False)
            assert "dl302_settings" in exported
            assert exported["dl302_settings"]["strm_embed_fid_anchor"] is True
            assert exported["dl302_settings"]["strm_mirror_sidecars"] is True
            assert "SECRET_PLAY_TOKEN_XYZ" not in json.dumps(exported)
            assert exported["media_targets"][0]["extra_config_json"] == json.dumps({"strm_path_map": "/strm => /media"})

            # 导入脱敏占位符必须保留原 dl2_url_token，且省略 account_name 不清空现有账号绑定
            import_payload = {
                "dl302_settings": {
                    "dl2_url_token": "***",
                    "strm_auto_refresh_media": True,
                },
                "monitor_sources": [
                    {
                        "name": "SrcOne",
                        "source_type": "account",
                        "dir_path": "/Watch",
                        "monitor_mode": "full_poll",
                        "enabled": True,
                    }
                ],
            }
            res_imp = backup_restore.import_declarative_config(db, import_payload, dry_run=False)
            assert res_imp["dry_run"] is False
            cfg_after = load_dl302_config(get_or_create_dl302_setting(db))
            assert cfg_after["dl2_url_token"] == "SECRET_PLAY_TOKEN_XYZ"
            assert cfg_after["strm_auto_refresh_media"] is True
            src_after = db.scalar(select(MonitorSource).where(MonitorSource.name == "SrcOne"))
            assert src_after.account_name == "acc_hub"
            assert src_after.monitor_mode == "full_poll"

            # 非法 monitor_mode 必须被拒
            with pytest.raises(ValueError):
                backup_restore.import_declarative_config(
                    db,
                    {
                        "monitor_sources": [
                            {
                                "name": "SrcBad",
                                "source_type": "account",
                                "dir_path": "/Watch",
                                "monitor_mode": "invalid_mode_xyz",
                            }
                        ]
                    },
                    dry_run=True,
                )
    finally:
        engine.dispose()
