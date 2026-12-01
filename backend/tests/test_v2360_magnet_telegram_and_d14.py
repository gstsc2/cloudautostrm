"""v2.36.0 回归测试：D-14 CAS 真库建表约束、D-9 日剧分类、D-13 短信错码 400、磁力搜索订阅 + 115 广告过滤 + Telegram 捕获与加密监控。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from app.core.crypto import ENC_PREFIX
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import (
    magnet_subscriptions,
    native_cas,
    offline_ad_filter,
    resource_search_providers,
    telegram_capture,
    telegram_user_monitor,
)
from app.services.monitor_organize.classify import load_rules, match_rule


def test_d14_native_cas_submit_on_go_legacy_schema(db_session, tmp_path, monkeypatch):
    """D-14: 在严格复刻生产 Go 时代 dl302.db（created_at/updated_at NOT NULL 无 DEFAULT）上提交 CAS 绝不 500。"""
    legacy_db = tmp_path / "dl302_legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE dl302_cas_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT UNIQUE NOT NULL,
            drive_type TEXT NOT NULL,
            account TEXT NOT NULL,
            base_path TEXT NOT NULL DEFAULT '',
            options_json TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            total_items INTEGER NOT NULL DEFAULT 0,
            done_items INTEGER NOT NULL DEFAULT 0,
            failed_items INTEGER NOT NULL DEFAULT 0,
            skipped_items INTEGER NOT NULL DEFAULT 0,
            total_bytes INTEGER NOT NULL DEFAULT 0,
            done_bytes INTEGER NOT NULL DEFAULT 0,
            current_item_id INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            finished_at DATETIME
        );
        CREATE TABLE dl302_cas_task_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            file_id TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            stage TEXT NOT NULL DEFAULT '',
            stage_done INTEGER NOT NULL DEFAULT 0,
            stage_total INTEGER NOT NULL DEFAULT 0,
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            error_class TEXT NOT NULL DEFAULT '',
            rapid_drive_types TEXT NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        );
        """
    )
    conn.close()
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(legacy_db))

    acc = DriveAccount(
        name="d14_189_acc",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=test",
        config_json='{"cookie":"COOKIE_LOGIN_USER=test"}',
        enabled=True,
    )
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            full_path="/媒体库/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv",
            name="冬季.S01E01.mkv",
            fid="fid_189_ep1",
            is_dir=False,
            size=1714848346,
        )
    )
    db_session.commit()

    # 阻止后台线程跑真实网络，仅校验同步 INSERT 阶段
    with patch.object(native_cas._CAS_EXEC_POOL, "submit") as mock_submit:
        task = native_cas.submit_native_cas_task(
            db_session,
            account=acc,
            base_paths=["/媒体库/电视剧/韩剧/冬季 (2026)"],
            cas_root_dir="/cas",
            fast_compute=True,
            run_async=True,
        )
        assert task["task_id"].startswith("cas-")
        assert task["total_items"] == 1
        assert mock_submit.call_count == 1

    verify_conn = sqlite3.connect(str(legacy_db))
    verify_conn.row_factory = sqlite3.Row
    item_row = verify_conn.execute(
        "SELECT * FROM dl302_cas_task_items WHERE task_id = ?",
        (task["task_id"],),
    ).fetchone()
    verify_conn.close()
    assert item_row is not None
    assert item_row["created_at"]
    assert item_row["updated_at"]
    assert item_row["name"] == "冬季.S01E01.mkv"


def test_d9_japanese_drama_classified_not_unclassified(db_session):
    """D-9: 日剧（如《父子刑警 (2014)》）必须归入「电视剧/韩剧（Emby 日韩剧库）」，不再掉进未分类。"""
    tv_rules = load_rules(db_session, media_type="tv", create_defaults=True)["tv"]
    rule, _reason = match_rule(
        tv_rules,
        {
            "original_language": "ja",
            "origin_country": ["JP"],
            "genre_ids": [80, 35],  # 犯罪/喜剧，非动画(16)
        },
    )
    assert rule is not None
    assert rule.target == "电视剧/韩剧"
    assert rule.name != "未分类"


def test_d13_sms_submit_wrong_code_returns_400_not_500(db_session, monkeypatch):
    """D-13: 短信验证码错误时接口必须抛 HTTP 400 DRIVE_ACCOUNT_AUTH_SMS_FAILED 而非 500。"""
    from app.api.routes import drive_accounts as da_routes

    fake_adapter = MagicMock()
    fake_adapter.submit_sms.side_effect = ValueError("短信验证码错误或已失效")
    fake_session = SimpleNamespace(
        account_id=1,
        drive_type="cloud189",
        method="sms",
        adapter=fake_adapter,
    )
    monkeypatch.setattr(da_routes, "get_auth_session", lambda sid: fake_session)

    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"user-agent": "pytest"})
    current = CurrentUser(user=SimpleNamespace(id=1, username="admin"), roles=["admin"], permissions=set())

    with pytest.raises(ApiError) as exc_info:
        da_routes.post_account_auth_sms_submit(
            fake_req,
            "fake-sid",
            SimpleNamespace(code="000000"),
            current=current,
            db=db_session,
        )
    assert exc_info.value.http_status == 400
    assert exc_info.value.code == "DRIVE_ACCOUNT_AUTH_SMS_FAILED"


def test_torznab_and_magnet_rss_xml_parsing():
    """测试 Torznab 与磁力 RSS XML 解析器（支持 magneturl、infohash 合成、size、seeders 与关键词过滤）。"""
    torznab_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <item>
          <title>Dune.Part.Two.2024.2160p.WEB-DL.mkv</title>
          <enclosure url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&amp;dn=Dune2" length="15000000000" type="application/x-bittorrent" />
          <torznab:attr name="seeders" value="88" />
        </item>
        <item>
          <title>Dune.Part.Two.2024.1080p.BluRay</title>
          <torznab:attr name="infohash" value="abcdef0123456789abcdef0123456789abcdef01" />
          <torznab:attr name="size" value="8500000000" />
          <torznab:attr name="seeders" value="42" />
        </item>
      </channel>
    </rss>"""
    items = resource_search_providers._parse_xml_magnet_items(
        torznab_xml,
        source_label="Torznab",
        keyword="Dune",
        filter_by_keyword=True,
    )
    assert len(items) == 2
    assert items[0]["drive_type"] == "magnet"
    assert items[0]["size_bytes"] == 15000000000
    assert "做种 88" in items[0]["content"]
    assert items[1]["shareurl"].startswith("magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01")


def test_offline_ad_filter_cleans_ads_and_preserves_media_and_subtitles():
    """测试 115 离线广告过滤引擎：精准清理广告文件/小视频/空广告目录，绝不误删正片、字幕与 NFO。"""
    deleted_batches: list[list[str]] = []

    class _Fake115Adapter:
        def get_fids(self, paths):
            return [{"file_path": paths[0], "fid": "root_cid"}]

        def ls_dir(self, cid):
            tree = {
                "root_cid": [
                    {"fid": "f_main", "file_name": "冬季.S01E01.2160p.mkv", "dir": False, "size": 1800 * 1024 * 1024},
                    {"fid": "f_srt", "file_name": "冬季.S01E01.zh.srt", "dir": False, "size": 45 * 1024},
                    {"fid": "f_nfo", "file_name": "tvshow.nfo", "dir": False, "size": 2048},
                    {"fid": "f_url", "file_name": "点击进入最新地址.url", "dir": False, "size": 256},
                    {"fid": "f_promo_mp4", "file_name": "片头宣传.mp4", "dir": False, "size": 12 * 1024 * 1024},
                    {"fid": "f_small_mp4", "file_name": "bonus_intro.mp4", "dir": False, "size": 8 * 1024 * 1024},
                    {"fid": "f_txt", "file_name": "免翻看片说明.txt", "dir": False, "size": 1024},
                    {"fid": "d_empty", "file_name": "sub_only_ads", "dir": True, "size": 0},
                ],
                "d_empty": [
                    {"fid": "f_apk", "file_name": "福利下载.apk", "dir": False, "size": 5 * 1024 * 1024},
                ],
            }
            return {"code": 0, "data": {"list": tree.get(cid, [])}}

        def delete(self, fids):
            deleted_batches.append(list(fids))
            return {"code": 0, "message": "success"}

    adapter = _Fake115Adapter()
    rules = offline_ad_filter.default_ad_filter_config()
    preview = offline_ad_filter.filter_offline_directory(adapter, "/离线下载", rules=rules, dry_run=True)
    assert preview["dry_run"] is True
    assert preview["deleted_count"] == 0
    matched_fids = {it["fid"] for it in preview["items"]}
    assert {"f_url", "f_promo_mp4", "f_small_mp4", "f_txt", "f_apk", "d_empty"}.issubset(matched_fids)
    assert "f_main" not in matched_fids
    assert "f_srt" not in matched_fids
    assert "f_nfo" not in matched_fids

    real = offline_ad_filter.filter_offline_directory(adapter, "/离线下载", rules=rules, dry_run=False)
    assert real["ok"] is True
    assert real["deleted_count"] == 5
    assert real["deleted_dirs"] == 1
    flat_deleted = {fid for b in deleted_batches for fid in b}
    assert "f_main" not in flat_deleted
    assert "f_srt" not in flat_deleted
    assert "f_nfo" not in flat_deleted


def test_magnet_subscription_filter_dedup_and_submit(db_session, monkeypatch):
    """测试磁力订阅创建、正则/体积筛选、115 提交与 info_hash 幂等去重。"""
    sub = magnet_subscriptions.create_magnet_subscription(
        db_session,
        {
            "name": "沙丘 4K 订阅",
            "keyword": "Dune",
            "include_regex": "2160p|4K",
            "exclude_regex": "TC|枪版",
            "min_size_mb": 1000,
            "savepath": "/离线下载/电影",
        },
    )
    fake_cands = [
        {
            "taskname": "Dune.2024.2160p.REMUX",
            "shareurl": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=Dune4K",
            "size_bytes": 20 * 1024 * 1024 * 1024,
            "info_hash": "1111111111111111111111111111111111111111",
        },
        {
            "taskname": "Dune.2024.2160p.TC枪版",
            "shareurl": "magnet:?xt=urn:btih:2222222222222222222222222222222222222222",
            "size_bytes": 5 * 1024 * 1024 * 1024,
            "info_hash": "2222222222222222222222222222222222222222",
        },
    ]
    monkeypatch.setattr(magnet_subscriptions, "_search_magnet_candidates", lambda db, **kw: (fake_cands, []))
    submit_calls = []
    monkeypatch.setattr(
        magnet_subscriptions,
        "submit_offline_task",
        lambda db, task, trigger="manual": (submit_calls.append(task.shareurl) or {"ok": True, "account_name": "115主号"}),
    )

    res1 = magnet_subscriptions.run_magnet_subscription(db_session, sub["id"], dry_run=False)
    assert res1["matched_count"] == 1
    assert res1["submitted_count"] == 1
    assert len(submit_calls) == 1

    # 第二次运行命中 info_hash 去重，不再重复提交
    res2 = magnet_subscriptions.run_magnet_subscription(db_session, sub["id"], dry_run=False)
    assert res2["matched_count"] == 0
    assert res2["submitted_count"] == 0
    assert len(submit_calls) == 1


def test_telegram_capture_extract_and_user_monitor_secret_encryption(db_session, monkeypatch):
    """测试 Telegram 链接提取（磁力 + 多网盘 + 提取码）、去重及个人号会话 Fernet 加密脱敏。"""
    sample_post = (
        "【4K 剧集】冬季 (2026) 全集\n"
        "夸克链接：https://pan.quark.cn/s/abc123456789 提取码：QWER\n"
        "115 磁力：magnet:?xt=urn:btih:abcdefabcdefabcdefabcdefabcdefabcdefabcd&dn=Winter2026"
    )
    links = telegram_capture.extract_resource_links(sample_post)
    assert len(links) == 2
    by_type = {x["drive_type"]: x for x in links}
    assert "magnet" in by_type
    assert "quark" in by_type
    assert "pwd=QWER" in by_type["quark"]["url"]

    # 验证个人号配置加密落库且接口层脱敏
    telegram_user_monitor.update_user_monitor_config(
        db_session,
        {
            "api_id": "123456",
            "api_hash": "super_secret_hash_xyz",
            "phone": "+8613800138000",
            "monitored_chats": [{"id": "-100123456", "title": "测试资源频道", "type": "channel", "enabled": True}],
        },
    )
    db_session.commit()
    raw_stored = db_session.execute(
        text("SELECT config_json FROM system_configs WHERE config_key = 'telegram_user_monitor'")
    ).scalar_one()
    assert str(raw_stored).startswith(ENC_PREFIX)
    assert "super_secret_hash_xyz" not in str(raw_stored)
    masked = telegram_user_monitor.get_user_monitor_config(db_session)
    assert masked["api_hash"] != "super_secret_hash_xyz"
    assert len(masked["monitored_chats"]) == 1


def test_d16_legacy_success_cas_status_does_not_500_on_all_endpoints(db_session, tmp_path, monkeypatch):
    """D-16 回归：向 dl302.db 写入历史 status='success' 任务与明细，断言 4 个 CAS/drivers 接口均返回合法 done 且可按 done 清理。"""
    import json
    from app.api.routes import dl302_settings as dl302_routes
    from app.services import dl302_cas

    db_file = tmp_path / "dl302_d16.db"
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(db_file))
    monkeypatch.setattr(dl302_cas.settings, "dl302_db_path", str(db_file))

    acc = DriveAccount(
        name="电信网盘D16",
        drive_type="cloud189",
        enabled=True,
        cookie="cookie=demo",
        config_json=json.dumps({"base_path": "/媒体库"}, ensure_ascii=False),
    )
    db_session.add(acc)
    db_session.commit()

    # 初始化库并直接插入历史 Go/旧版残留的 status='success' 记录
    conn = native_cas._connect_db()
    try:
        now = native_cas._now_iso()
        conn.execute(
            """
            INSERT INTO dl302_cas_tasks
                (task_id, drive_type, account, base_path, status, total_items, done_items,
                 failed_items, skipped_items, total_bytes, done_bytes, current_item_id, last_error,
                 created_at, updated_at, finished_at)
            VALUES (?, ?, ?, ?, 'success', 1, 1, 0, 0, 1024, 1024, 0, '', ?, ?, ?)
            """,
            ("cas-legacy-success-1", "cloud189", "电信网盘D16", "/媒体库", now, now, now),
        )
        conn.execute(
            """
            INSERT INTO dl302_cas_task_items
                (task_id, file_id, file_path, name, size, status, stage, stage_done, stage_total,
                 created_at, updated_at)
            VALUES (?, 'fid-1', '/媒体库/test.mkv', 'test.mkv', 1024, 'success', 'done', 1024, 1024, ?, ?)
            """,
            ("cas-legacy-success-1", now, now),
        )
        conn.commit()
    finally:
        conn.close()

    # 1) GET /api/dl302/cas/tasks/{task_id}
    task_out = dl302_routes.get_dl302_cas_task_detail("cas-legacy-success-1")
    assert task_out.status == "done"

    # 2) GET /api/dl302/cas/tasks/{task_id}/items
    items_out = dl302_routes.get_dl302_cas_task_item_list("cas-legacy-success-1")
    assert len(items_out) == 1
    assert items_out[0].status == "done"

    # 3) GET /api/dl302/cas/accounts/{account_id}/tasks
    list_out = dl302_routes.get_dl302_cas_task_list(acc.id, db_session)
    assert len(list_out.tasks) == 1
    assert list_out.tasks[0].status == "done"

    # 4) GET /api/dl302/drivers
    drivers_out = dl302_routes.get_dl302_supported_drivers(db_session)
    matched_acc = [
        a for drv in drivers_out for a in drv.accounts if a.account_id == acc.id
    ]
    assert len(matched_acc) == 1
    assert matched_acc[0].cas_task is not None
    assert matched_acc[0].cas_task.status == "done"

    # 5) purge(statuses=["done"]) 也能对称清理历史 status='success' 记录
    purged = dl302_cas.purge_dl302_cas_tasks(db_session, account_id=acc.id, statuses=["done"])
    assert purged["deleted_tasks"] == 1
    assert purged["deleted_items"] == 1


def test_v2362_cas_observability_hashes_and_hit_vs_probed_drives(db_session, tmp_path, monkeypatch):
    """v2.36.2: 验证 CAS 任务详情与明细分开返回 truncated hashes、rapid_hit_drives 与 rapid_probed_drives。"""
    import json
    from unittest.mock import MagicMock, patch

    from app.api.routes import dl302_settings as dl302_routes
    from app.services import cas_rapid_upload, dl2_redirect

    db_file = tmp_path / "dl302_obs.db"
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(db_file))
    monkeypatch.setattr(native_cas.settings, "app_data_dir", str(tmp_path))

    acc_src = DriveAccount(
        name="源天翼Obs",
        drive_type="cloud189",
        enabled=True,
        cookie="c=1",
        config_json=json.dumps({"base_path": "/媒体库"}, ensure_ascii=False),
    )
    acc_q = DriveAccount(name="目标夸克Obs", drive_type="quark", enabled=True, cookie="c=2")
    acc_115 = DriveAccount(name="目标115Obs", drive_type="115", enabled=True, cookie="UID=1_A_1; CID=x; SEID=y")
    db_session.add_all([acc_src, acc_q, acc_115])
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_src.id,
            drive_type="cloud189",
            full_path="/媒体库/电影/测试Obs.mkv",
            name="测试Obs.mkv",
            fid="fid-obs-1",
            is_dir=False,
            size=64,
        )
    )
    db_session.commit()

    # 预先写入 hash cache 避免真实网络下载
    sample_hashes = cas_rapid_upload.FileHashes(
        size=64,
        md5="0123456789abcdef0123456789abcdef",
        sha1="fedcba9876543210fedcba9876543210fedcba98",
        sha256="a" * 64,
        pre_sha1="b" * 40,
        pre_md5="c" * 32,
        slice_md5="d" * 32,
    )
    native_cas.save_cached_hashes(acc_src.id, "/媒体库/电影/测试Obs.mkv", "fid-obs-1", sample_hashes)

    # 模拟：探测了 quark 与 115 两盘，但仅 quark 真正命中秒传、115 未命中
    def _fake_rapid(ad, dt, **kwargs):
        if dt == "quark":
            return cas_rapid_upload.RapidUploadResult(drive_type="quark", matched=True, file_id="q-fid-1")
        return cas_rapid_upload.RapidUploadResult(drive_type=dt, matched=False, reason="未命中秒传")

    with (
        patch.object(native_cas.AdapterFactory, "create_adapter", return_value=MagicMock()),
        patch.object(cas_rapid_upload, "attempt_rapid_upload", side_effect=_fake_rapid),
        patch.object(native_cas.cloud189_upload, "upload_stream", return_value={}),
        patch("app.db.session.SessionLocal", return_value=db_session),
        patch.object(db_session, "__enter__", return_value=db_session),
        patch.object(db_session, "__exit__", return_value=False),
    ):
        task = native_cas.submit_native_cas_task(
            db_session,
            account=acc_src,
            base_paths=["/媒体库"],
            cas_root_dir="/cas",
            fast_compute=True,
            run_async=False,
        )

    detail = dl302_routes.get_dl302_cas_task_detail(str(task["task_id"]))
    items = dl302_routes.get_dl302_cas_task_item_list(str(task["task_id"]))

    # 1) 任务详情与明细均截断展示 hashes（形如 01234567...cdef，非完整长串）
    assert detail.hashes is not None
    assert detail.hashes["md5"] == "01234567...cdef"
    assert "..." in detail.hashes["sha256"]
    assert items[0].hashes == detail.hashes

    # 2) rapid_hit_drives 仅含真正命中的 quark；rapid_probed_drives 包含探测过的 quark + 115
    assert detail.rapid_hit_drives == ["quark"]
    assert set(detail.rapid_probed_drives) == {"quark", "115"}
    assert items[0].rapid_hit_drives == ["quark"]
    assert set(items[0].rapid_probed_drives) == {"quark", "115"}
    assert len(items[0].rapid_results) == 2


def test_v2362_cas_rapid_dry_run_readonly_zero_files_created(db_session, tmp_path, monkeypatch):
    """v2.36.2: 单文件只读秒传试算接口绝不落文件、不调 commitMultiUploadFile、不写任务行。"""
    import json
    from unittest.mock import MagicMock, patch

    from app.api.routes import dl302_settings as dl302_routes
    from app.schemas.dl302_settings import DL302CASRapidDryRunIn
    from app.services import cas_rapid_upload, cloud189_upload

    db_file = tmp_path / "dl302_dry.db"
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(db_file))
    monkeypatch.setattr(native_cas.settings, "app_data_dir", str(tmp_path))

    acc_q = DriveAccount(name="夸克源Dry", drive_type="quark", enabled=True, cookie="k=v")
    acc_189 = DriveAccount(name="天翼目标Dry", drive_type="cloud189", enabled=True, cookie="c=1")
    db_session.add_all([acc_q, acc_189])
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_q.id,
            drive_type="quark",
            full_path="/媒体库/电影/Demo.mkv",
            name="Demo.mkv",
            fid="fid-dry-1",
            is_dir=False,
            size=102400,
        )
    )
    db_session.commit()

    native_cas.save_cached_hashes(
        acc_q.id,
        "/媒体库/电影/Demo.mkv",
        "fid-dry-1",
        cas_rapid_upload.FileHashes(
            size=102400,
            md5="11112222333344445555666677778888",
            sha1="aaaa" * 10,
            sha256="bbbb" * 16,
            pre_sha1="cccc" * 10,
            pre_md5="dddd" * 8,
            slice_md5="11112222333344445555666677778888",
        ),
    )

    fake_189 = MagicMock()
    fake_189._session = MagicMock()
    fake_189._upload_session_key = "sk-dry"
    api_calls: list[str] = []

    def _fake_189_api(ad, sess, *, uri, **kw):
        api_calls.append(uri)
        return {"code": "SUCCESS", "data": {"uploadFileId": "uf-dry-1", "fileDataExists": 1}}

    with (
        patch.object(native_cas.AdapterFactory, "create_adapter", return_value=fake_189),
        patch.object(cloud189_upload, "_get_rsa_key", return_value=("PUB", "PK1")),
        patch.object(cloud189_upload, "_upload_api_get", side_effect=_fake_189_api),
    ):
        out = dl302_routes.post_dl302_cas_rapid_dry_run(
            acc_q.id,
            DL302CASRapidDryRunIn(file_path="/媒体库/电影/Demo.mkv"),
            db=db_session,
        )

    assert out.read_only is True
    assert out.file_created is False
    assert out.hash_source == "cache"
    assert out.hashes is not None and out.hashes["md5"] == "11112222...8888"
    assert out.rapid_hit_drives == ["cloud189"]
    assert out.targets[0].probe_mode == "protocol_check_only"
    assert out.targets[0].matched is True
    assert out.targets[0].file_created is False
    # 核心断言：仅调用 initMultiUpload，绝未调用 commitMultiUploadFile，且未创建任何 CAS 任务或 .cas 文件
    assert api_calls == ["/person/initMultiUpload"]
    assert native_cas.get_native_cas_engine_stats()["total_tasks"] == 0
    assert native_cas.get_native_cas_engine_stats()["local_cas_files"] == 0


def test_v2362_resource_search_token_masking_and_juying_provider(db_session, monkeypatch):
    """v2.36.2: 验证 GET /api/resource-search/sources 脱敏 CloudSaver JWT 与 Torznab/聚影 API Key，且聚影可解析 115 链接。"""
    import json
    from unittest.mock import MagicMock

    from app.services import resource_search, resource_search_providers

    raw_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ1c2VyIjoiZGVtbyJ9.signature123"
    resource_search.update_source(
        db_session,
        "cloudsaver",
        {"enabled": True, "server": "http://127.0.0.1:8008", "username": "demo", "password": "pw1", "token": raw_jwt},
    )
    resource_search.update_source(
        db_session,
        "juying",
        {"enabled": True, "server": "https://www.jying.top", "token": "jy_secret_api_key_999"},
    )
    db_session.commit()

    # 1) list_sources 绝不返回明文 JWT / API Key / 密码，统一返回 "***" + configured=True
    sources = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert sources["cloudsaver"]["token"] == "***"
    assert sources["cloudsaver"]["password"] == "***"
    assert sources["cloudsaver"]["configured"] is True
    assert sources["cloudsaver"]["token_configured"] is True
    assert raw_jwt not in json.dumps(sources)
    assert sources["juying"]["token"] == "***"
    assert sources["juying"]["configured"] is True
    assert "jy_secret_api_key_999" not in json.dumps(sources)

    # 2) 前端回传 "***" 时绝不覆盖数据库真实凭据
    resource_search.update_source(db_session, "cloudsaver", {"enabled": True, "token": "***", "password": "***"})
    db_session.commit()
    rows = resource_search.ensure_default_sources(db_session)
    stored_cs = json.loads(rows["cloudsaver"].config_json)
    assert stored_cs["token"] == raw_jwt
    assert stored_cs["password"] == "pw1"

    # 3) JuyingProvider 个人 API Key 模式可拉取 115 + 夸克资源并自动拼接提取码
    resp_movies = MagicMock(status_code=200, text=json.dumps({"status": "success", "results": [{"id": 88, "title": "沙丘2"}]}))
    resp_movies.json.return_value = {"status": "success", "results": [{"id": 88, "title": "沙丘2"}]}
    resp_res = MagicMock(
        status_code=200,
        text=json.dumps(
            {
                "status": "success",
                "resources": [
                    {
                        "resource_type": "115",
                        "share_link": "https://115cdn.com/s/sw3abc123",
                        "extraction_code": "a1b2",
                        "description": "4K REMUX",
                        "file_size": "52GB",
                    }
                ],
            }
        ),
    )
    resp_res.json.return_value = json.loads(resp_res.text)

    monkeypatch.setattr(resource_search_providers.requests, "get", MagicMock(side_effect=[resp_movies, resp_res]))
    jy = resource_search_providers.get_provider("juying")
    assert jy is not None
    res = jy.search("沙丘2", 0, config={"server": "https://www.jying.top", "token": "jy_secret_api_key_999"})
    assert res.error is None
    assert len(res.items) == 1
    assert res.items[0]["drive_type"] == "115"
    assert res.items[0]["shareurl"] == "https://115cdn.com/s/sw3abc123?pwd=a1b2"
    assert res.items[0]["source_key"] == "juying"


def test_d17_and_d18_cas_playback_all_path_shapes_and_default_purge_done(db_session, tmp_path, monkeypatch):
    """D-17 + D-18 回归：验证 /dl2/cas/ 四种路径形状（无 .cas / 带 .cas / 带驱动前缀 / /dl2/189/cas/）不再报 501，且默认 purge 可清理 done 任务。"""
    import json
    from unittest.mock import patch

    import pytest

    from app.services import dl2_redirect, dl302_cas

    db_file = tmp_path / "dl302_d1718.db"
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(db_file))
    monkeypatch.setattr(dl302_cas.settings, "dl302_db_path", str(db_file))
    monkeypatch.setattr(native_cas.settings, "app_data_dir", str(tmp_path))

    acc_189 = DriveAccount(name="天翼D17", drive_type="cloud189", enabled=True, cookie="c=1")
    db_session.add(acc_189)
    db_session.commit()

    # 写入真实 .cas 清单文件
    cas_file = tmp_path / "cas_store" / "cas" / "电视剧" / "韩剧" / "冬季 (2026)" / "Season 01" / "冬季.S01E01.mkv.cas"
    cas_file.parent.mkdir(parents=True, exist_ok=True)
    cas_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "冬季.S01E01.mkv",
                "rel_path": "电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv",
                "size": 123456,
                "sources": [
                    {
                        "drive": "189",
                        "drive_type": "cloud189",
                        "account_id": acc_189.id,
                        "fid": "fid-w1",
                        "path": "/媒体库/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv",
                        "role": "origin",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    fake_link = dl2_redirect.DirectLink(
        url="https://cdn.example.com/w1.mkv",
        account_id=acc_189.id,
        account_name="天翼D17",
        fid="fid-w1",
        size=123456,
        mode="redirect",
    )

    dl2_redirect.dl2_link_cache.clear()
    with patch.object(dl2_redirect, "_resolve_drive_link", return_value=fake_link):
        # 1) /dl2/cas/<rel_path>（不带 .cas 后缀）
        link1, *_ = dl2_redirect.resolve_for_redirect(db_session, "cas", "电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv", nocache=True)
        assert link1.fid == "fid-w1"
        # 2) /dl2/cas/189/<rel_path>（带首选驱动前缀且不带 .cas）
        link2, *_ = dl2_redirect.resolve_for_redirect(db_session, "cas", "189/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv", nocache=True)
        assert link2.fid == "fid-w1"
        # 3) /dl2/cas/<rel_path>.cas（带 .cas 后缀）
        link3, *_ = dl2_redirect.resolve_for_redirect(db_session, "cas", "电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv.cas", nocache=True)
        assert link3.fid == "fid-w1"
        # 4) /dl2/189/cas/<rel_path>
        link4, *_ = dl2_redirect.resolve_for_redirect(db_session, "189", "cas/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv", nocache=True)
        assert link4.fid == "fid-w1"

    # 不存在的 /dl2/cas/... 必须返回 404 Dl2PathNotFoundError，绝不是 501 Dl2DriveUnsupportedError
    with pytest.raises(dl2_redirect.Dl2PathNotFoundError):
        dl2_redirect.resolve_for_redirect(db_session, "cas", "不存在的片子.mkv", nocache=True)

    # D-18: 默认无参 purge（statuses=None）必须能清掉 done 态任务，且不误删 running 任务
    conn = native_cas._connect_db()
    try:
        now = native_cas._now_iso()
        conn.execute(
            """
            INSERT INTO dl302_cas_tasks
                (task_id, drive_type, account, base_path, status, total_items, done_items,
                 failed_items, skipped_items, total_bytes, done_bytes, current_item_id, last_error,
                 created_at, updated_at, finished_at)
            VALUES
                ('cas-done-d18', 'cloud189', '天翼D17', '/媒体库', 'done', 1, 1, 0, 0, 100, 100, 0, '', ?, ?, ?),
                ('cas-run-d18', 'cloud189', '天翼D17', '/媒体库', 'running', 1, 0, 0, 0, 100, 0, 0, '', ?, ?, NULL)
            """,
            (now, now, now, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    purged = dl302_cas.purge_dl302_cas_tasks(db_session, statuses=None)
    assert purged["deleted_tasks"] == 1
    assert purged["task_ids"] == ["cas-done-d18"]


def test_d19_d20_and_juying_daily_checkin(db_session, tmp_path, monkeypatch):
    """D-19/D-20/D-17 媒体库前缀容错 + 聚影每日签到回归。"""
    import json
    from unittest.mock import MagicMock, patch

    from app.api.routes import dl302_settings as dl302_routes
    from app.schemas.dl302_settings import DL302CASRapidDryRunIn
    from app.services import cas_rapid_upload, dl2_redirect, resource_search

    db_file = tmp_path / "dl302_d1920.db"
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(db_file))
    monkeypatch.setattr(native_cas.settings, "app_data_dir", str(tmp_path))

    acc_189 = DriveAccount(name="天翼D20", drive_type="cloud189", enabled=True, cookie="c=1")
    acc_q = DriveAccount(name="夸克D20", drive_type="quark", enabled=True, cookie="k=v")
    db_session.add_all([acc_189, acc_q])
    db_session.commit()

    # 仅在 acc_189 写入 hash cache；acc_q 未扫 lsdir 且无本号缓存
    fp = "/媒体库/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv"
    native_cas.save_cached_hashes(
        acc_189.id,
        fp,
        "fid-189-w1",
        cas_rapid_upload.FileHashes(
            size=1714848346,
            md5="aaaa" * 8,
            sha1="bbbb" * 10,
            sha256="cccc" * 16,
            pre_sha1="dddd" * 10,
            pre_md5="eeee" * 8,
            slice_md5="ffff" * 8,
        ),
    )

    # D-20 + D-19: 对 acc_q（无本号缓存）调 rapid-dry-run，必须跨账号命中 cross_account_cache 且分开 rapid_hit_drives / rapid_ready_drives
    with patch.object(native_cas.AdapterFactory, "create_adapter", return_value=MagicMock(cookie="k=v", headers={})):
        out = dl302_routes.post_dl302_cas_rapid_dry_run(
            acc_q.id,
            DL302CASRapidDryRunIn(file_path=fp, target_account_ids=[acc_q.id]),
            db=db_session,
        )
    assert out.hash_source == "cross_account_cache"
    assert out.size == 1714848346
    assert out.rapid_hit_drives == []
    assert out.rapid_ready_drives == ["quark"]
    assert out.targets[0].confidence == "precheck"

    # D-17 容错：/dl2/cas/媒体库/...（带媒体库前缀）也能自动剥离首段命中 .cas
    cas_file = tmp_path / "cas_store" / "cas" / "电视剧" / "韩剧" / "冬季 (2026)" / "Season 01" / "冬季.S01E01.mkv.cas"
    cas_file.parent.mkdir(parents=True, exist_ok=True)
    cas_file.write_text(json.dumps({"name": "冬季.S01E01.mkv", "sources": []}), encoding="utf-8")
    assert native_cas.read_local_cas_manifest("媒体库/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv", cas_root_dir="/cas") is not None

    # 聚影每日签到：个人 X-API-Key 模式成功签到并记录结果
    resource_search.update_source(
        db_session,
        "juying",
        {"enabled": True, "checkin_enabled": True, "server": "https://www.jying.top", "token": "jy_key_test"},
    )
    db_session.commit()
    fake_resp = MagicMock(
        status_code=200,
        text=json.dumps(
            {
                "status": "success",
                "message": "签到成功！获得 5 积分",
                "points_awarded": 5,
                "checked_today": True,
                "my_total_days": 12,
                "today": "2026-12-01",
            },
            ensure_ascii=False,
        ),
    )
    fake_resp.json.return_value = json.loads(fake_resp.text)
    with patch.object(resource_search.requests, "post", return_value=fake_resp) as mock_post:
        ck = resource_search.checkin_juying_source(db_session, trigger="manual")
    assert ck["ok"] is True
    assert ck["checked_today"] is True
    assert ck["points_awarded"] == 5
    assert ck["my_total_days"] == 12
    assert mock_post.call_args[0][0] == "https://www.jying.top/api/key/v1/checkin/do/"
    srcs = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert srcs["juying"]["last_checkin_result"] == "签到成功！获得 5 积分"
    assert srcs["juying"]["token"] == "***"


def test_re0_search_provider_checkin_and_cloudflare_detection(db_session, monkeypatch):
    """v2.36.3: 验证 RE0 (re0.me) 搜索源（Cookie 详情提取 115 链接 + Cloudflare 403 明确报错）与 Next-Action 签到脱敏。"""
    from unittest.mock import MagicMock, patch

    from app.services import resource_search, resource_search_providers

    # 1) Cookie 搜索：列表页 -> 详情页提取 115 链接与提取码
    search_html = '<a href="/movie/abc123456">沙丘2</a>'
    detail_html = (
        "<title>沙丘2 - RE0</title>"
        '<div>https://115cdn.com/s/sw9re0test 提取码：q1w2</div>'
    )
    r_search = MagicMock(status_code=200, headers={}, text=search_html)
    r_detail = MagicMock(status_code=200, headers={}, text=detail_html)
    monkeypatch.setattr(resource_search_providers.requests, "get", MagicMock(side_effect=[r_search, r_detail]))

    re0 = resource_search_providers.get_provider("re0")
    assert re0 is not None
    res = re0.search("沙丘2", 0, config={"server": "https://re0.me", "token": "cf_clearance=demo; session=xyz"})
    assert res.error is None
    assert len(res.items) == 1
    assert res.items[0]["drive_type"] == "115"
    assert res.items[0]["shareurl"] == "https://115cdn.com/s/sw9re0test?pwd=q1w2"
    assert res.items[0]["source_key"] == "re0"

    # 2) Cloudflare Turnstile 403 必须如实拦截并报 CloudflareChallenge，绝不绕过
    cf_resp = MagicMock(
        status_code=403,
        headers={"cf-mitigated": "challenge"},
        text="<html><title>Just a moment...</title>challenges.cloudflare.com/turnstile</html>",
    )
    monkeypatch.setattr(resource_search_providers.requests, "get", MagicMock(return_value=cf_resp))
    res_cf = re0.search("沙丘2", 0, config={"server": "https://re0.me", "token": "cf_clearance=expired; session=xyz"})
    assert res_cf.error_class == "CloudflareChallenge"
    assert "Cloudflare" in str(res_cf.error)

    # 3) RE0 Next.js Server Action 签到 + 凭据脱敏
    resource_search.update_source(
        db_session,
        "re0",
        {
            "enabled": True,
            "checkin_enabled": True,
            "checkin_is_gambler": False,
            "server": "https://re0.me",
            "username": "action_hash_demo_1234",
            "token": "cf_clearance=ok; session=secret_val",
        },
    )
    db_session.commit()

    # 列表返回脱敏，绝不暴露 Cookie 明文
    srcs = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert srcs["re0"]["token"] == "***"
    assert srcs["re0"]["configured"] is True
    assert "secret_val" not in str(srcs)

    ok_rsc = MagicMock(status_code=200, headers={}, text='1:{"message":"签到成功，获得 8 积分"}')
    with patch.object(resource_search.requests, "post", return_value=ok_rsc) as mock_post:
        ck = resource_search.checkin_re0_source(db_session, trigger="manual")
    assert ck["ok"] is True
    assert ck["checked_today"] is True
    assert ck["points_awarded"] == 8
    assert mock_post.call_args.kwargs["headers"]["Next-Action"] == "action_hash_demo_1234"

    # 4) Cloudflare 拦截签到时明确报错
    with patch.object(resource_search.requests, "post", return_value=cf_resp):
        ck_cf = resource_search.checkin_re0_source(db_session, trigger="manual")
    assert ck_cf["ok"] is False
    assert "Cloudflare" in ck_cf["message"]


def test_d21_d22_d23_cas_dedupe_migrate_hooks_and_list_progress(db_session, monkeypatch):
    """D-21 幂等复用 CAS 副本 + D-22 switch_strm=false 不建 .strm + D-23 migrate 列表返回完整进度 + 聚影首填 Key 自动启用。"""
    import json
    from unittest.mock import MagicMock, patch

    from app.models.operation_log import OperationLog
    from app.services import cas_rapid_upload, library_migrate, resource_search

    # D-21 / D-29: 目标目录已存在同哈希同体积文件时直接复用 fid，不重复触发秒传创建 (1)(2)
    fake_adapter = MagicMock()
    fake_adapter.get_fids.return_value = [
        {"fid": "existing-fid-999", "file_name": "ep05.mkv", "size": 522285860, "md5": "a" * 32, "dir": False}
    ]
    hashes = cas_rapid_upload.FileHashes(
        size=522285860, md5="a" * 32, sha1="b" * 40, sha256="c" * 64, pre_sha1="d" * 40, pre_md5="e" * 32, slice_md5="a" * 32
    )
    with patch.object(cas_rapid_upload, "_rapid_quark_like") as mock_rapid:
        res = cas_rapid_upload.attempt_rapid_upload(
            fake_adapter,
            "quark",
            parent_path="/cas/电视剧/剧A/Season 01",
            file_name="ep05.mkv",
            hashes=hashes,
            dedupe=True,
        )
    assert res.matched is True
    assert res.reused is True
    assert res.file_id == "existing-fid-999"
    assert mock_rapid.call_count == 0

    # D-22: switch_strm=False 时 _run_hooks 绝不调用 rebuild_dl302_strm 或 _refresh_emby
    acc = DriveAccount(name="天翼D22", drive_type="cloud189", enabled=True, cookie="c=1")
    db_session.add(acc)
    db_session.commit()
    with (
        patch.object(library_migrate, "refresh_drive_account_lsdir_paths", return_value=MagicMock(scanned_dirs=1)),
        patch.object(library_migrate, "rebuild_dl302_strm") as mock_rebuild,
        patch.object(library_migrate, "_refresh_emby") as mock_emby,
    ):
        hooks = library_migrate._run_hooks(
            db_session,
            job_id=999,
            detail={"dst_account": "天翼D22", "src_account": "", "dst_path": "/媒体库/_mig_t1", "switch_strm": False},
        )
    assert mock_rebuild.call_count == 0
    assert mock_emby.call_count == 0
    assert hooks["strm"]["skipped"] is True

    # D-23: list_jobs 返回完整 done_items / total_items / done_bytes / total_bytes / progress / current_file
    op = OperationLog(
        module=library_migrate.MODULE,
        action=library_migrate.ACTION,
        target_type="library_work",
        target_id="/媒体库/电视剧/测试",
        target_name="测试",
        trigger="manual",
        status="running",
        summary="搬运中",
        detail_json=json.dumps(
            {
                "transfer_backend": "native",
                "src_account": "夸克",
                "dst_account": "天翼D22",
                "src_path": "/媒体库/电视剧/测试",
                "dst_path": "/媒体库/_mig_t1",
                "switch_strm": False,
                "done_items": 1,
                "total_items": 2,
                "done_bytes": 1714848346,
                "total_bytes": 3344015441,
                "progress": 51.3,
                "current_file": "Season 01/E02.mkv",
                "stage": "copying",
            },
            ensure_ascii=False,
        ),
    )
    db_session.add(op)
    db_session.commit()
    jobs = library_migrate.list_jobs(db_session, limit=5)
    assert len(jobs) >= 1
    j0 = jobs[0]
    assert j0["done_items"] == 1
    assert j0["total_items"] == 2
    assert j0["done_bytes"] == 1714848346
    assert j0["total_bytes"] == 3344015441
    assert j0["progress"] == 51.3
    assert j0["current_file"] == "Season 01/E02.mkv"

    # 聚影首次填 Key（不传 enabled）自动启用
    row = resource_search.update_source(db_session, "juying", {"token": "new_jy_key_auto_on"})
    db_session.commit()
    assert row.enabled is True


def test_source_drive_scopes_short_circuit_before_http(db_session, monkeypatch):
    """方案 A：搜索源按 drive_scopes 在发 HTTP 请求前短路跳过，避免非 115 追番消耗聚影/RE0 频次。"""
    from app.models.drive_account import DriveAccount
    from app.services import resource_search, resource_search_providers as rsp

    resource_search.clear_suggestions_cache()
    resource_search.reset_search_circuit_breakers()

    # 1) 默认作用域核验：juying / re0 / torznab / magnet_rss 默认为 ["115", "magnet"]
    srcs = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert srcs["juying"]["drive_scopes"] == ["115", "magnet"]
    assert srcs["re0"]["drive_scopes"] == ["115", "magnet"]
    assert srcs["torznab"]["drive_scopes"] == ["115", "magnet"]
    assert srcs["magnet_rss"]["drive_scopes"] == ["115", "magnet"]
    assert srcs["net"]["drive_scopes"] == []

    # 启用 juying / re0 / torznab，关闭其他源
    for k in ("net", "cloudsaver", "pansou", "magnet_rss"):
        resource_search.update_source(db_session, k, {"enabled": False})
    resource_search.update_source(db_session, "juying", {"enabled": True, "token": "jy_scope_key"})
    resource_search.update_source(db_session, "re0", {"enabled": True, "token": "re0_scope_key"})
    resource_search.update_source(db_session, "torznab", {"enabled": True, "server": "http://127.0.0.1:9696/1/api", "token": "tz_key"})
    db_session.commit()

    # 仅启用夸克账号（无 115 / 无离线账号）
    acc_quark = DriveAccount(
        name="scope-quark",
        drive_type="quark",
        cookie="k=v",
        enabled=True,
        runtime_status="active",
        priority=10,
    )
    db_session.add(acc_quark)
    db_session.commit()

    called_sources: list[str] = []

    def _spy_juying(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        called_sources.append("juying")
        return rsp.ProviderResult(
            items=[
                {
                    "taskname": f"{keyword} 115资源",
                    "shareurl": "https://115cdn.com/s/sw999999?pwd=abcd",
                    "drive_type": "115",
                },
                {
                    "taskname": f"{keyword} 夸克资源",
                    "shareurl": "https://pan.quark.cn/s/qk999999",
                    "drive_type": "quark",
                },
            ]
        )

    def _spy_re0(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        called_sources.append("re0")
        return rsp.ProviderResult(
            items=[
                {
                    "taskname": f"{keyword} RE0 115",
                    "shareurl": "https://115cdn.com/s/sw888888",
                    "drive_type": "115",
                }
            ]
        )

    def _spy_torznab(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        called_sources.append("torznab")
        return rsp.ProviderResult(
            items=[
                {
                    "taskname": f"{keyword} 磁力",
                    "shareurl": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                    "drive_type": "magnet",
                }
            ]
        )

    monkeypatch.setattr(rsp.JuyingProvider, "search", _spy_juying)
    monkeypatch.setattr(rsp.Re0Provider, "search", _spy_re0)
    monkeypatch.setattr(rsp.TorznabProvider, "search", _spy_torznab)

    # 2) 无 115 账号时：全局搜索直接短路，聚影/RE0/Torznab 零调用，且返回明确跳过原因
    items, _upd, msg = resource_search.fetch_task_suggestions(db_session, "三体", 0)
    assert items == []
    assert called_sources == []
    assert msg and "已按适用网盘跳过" in msg

    # 3) 新增 115 账号（支持离线）后：
    acc_115 = DriveAccount(
        name="scope-115",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        enabled=True,
        runtime_status="active",
        priority=20,
    )
    db_session.add(acc_115)
    db_session.commit()

    # 3a) 关键词订阅或夸克追剧限定 drive_types=["quark"] / drive_type="quark" -> 仍零调用聚影/RE0/Torznab
    called_sources.clear()
    items_qk, _upd, msg_qk = resource_search.fetch_task_suggestions(db_session, "三体", 0, drive_types=["quark"], refresh=True)
    assert items_qk == []
    assert called_sources == []
    assert msg_qk and "已按适用网盘跳过" in msg_qk

    called_sources.clear()
    items_qk2, _upd, _msg = resource_search.fetch_task_suggestions(db_session, "三体", 0, drive_type="quark", refresh=True)
    assert items_qk2 == []
    assert called_sources == []

    # 3b) 不限网盘或限定 115 / magnet -> 正常触发聚影/RE0/Torznab
    called_sources.clear()
    items_115, _upd, _msg = resource_search.fetch_task_suggestions(db_session, "三体", 0, drive_type="115", refresh=True)
    assert sorted(called_sources) == ["juying", "re0", "torznab"]
    assert any(it.get("drive_type") == "115" for it in items_115)

    called_sources.clear()
    items_mag, _upd, _msg = resource_search.fetch_task_suggestions(db_session, "三体", 0, drive_type="magnet", refresh=True)
    assert sorted(called_sources) == ["juying", "re0", "torznab"]
    assert any(it.get("drive_type") == "magnet" and it.get("requires_offline") is True for it in items_mag)

    # 4) 用户手动清空聚影 drive_scopes=[]（不限）后，即使限定 quark 也会调用聚影并拿到夸克结果
    resource_search.update_source(db_session, "juying", {"drive_scopes": []})
    db_session.commit()
    srcs_after = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert srcs_after["juying"]["drive_scopes"] == []

    called_sources.clear()
    items_open, _upd, _msg = resource_search.fetch_task_suggestions(db_session, "三体", 0, drive_type="quark")
    assert called_sources == ["juying"]
    assert len(items_open) == 1 and items_open[0]["drive_type"] == "quark"

    # 5) 直调 Provider 内部双重保险：传入 drive_types=["quark"] 时不发 HTTP
    monkeypatch.setattr(rsp.requests, "get", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not send HTTP")))
    res_tz = rsp.MagnetRssProvider().search("test", 0, drive_types=["quark"], config={"server": "https://example.com/rss"})
    assert res_tz.items == [] and res_tz.error is None


def test_lsdir_scan_four_protections_and_strm_no_prune(db_session, tmp_path, monkeypatch):
    """验证大盘首扫/STRM 四项防护：并发闸门+分盘限速、限流退避降速+容错、Checkpoint断点续扫、半截刷新禁删孤儿。"""
    import json
    import threading
    import time
    from app.core.settings import settings
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import dl302_settings, dl302_strm, drive_account_lsdir_scan as scan_mod
    from app.services import drive_account_lsdir_static_state as state_mod

    # 1) 分盘保守默认速率 & 全局扫盘并发闸门
    monkeypatch.setattr(settings, "drive_account_lsdir_scan_rate_limit_per_second", 1.0)
    assert scan_mod._resolve_initial_scan_rps("115") == 0.5
    assert scan_mod._resolve_initial_scan_rps("cloud189") == 1.0

    monkeypatch.setattr(settings, "drive_account_lsdir_scan_max_concurrency", 1)
    active_now = 0
    max_observed = 0
    guard = threading.Lock()

    def _worker_slot(aid: int) -> None:
        nonlocal active_now, max_observed
        with scan_mod._acquire_global_scan_slot(aid, "test"):
            with guard:
                active_now += 1
                max_observed = max(max_observed, active_now)
            time.sleep(0.05)
            with guard:
                active_now -= 1

    t1 = threading.Thread(target=_worker_slot, args=(101,))
    t2 = threading.Thread(target=_worker_slot, args=(102,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert max_observed == 1

    # 隔离状态文件目录到 tmp_path，避免污染本地 cache
    monkeypatch.setattr(state_mod, "_resolve_drive_account_lsdir_state_base_dir", lambda: str(tmp_path / "cache"))
    monkeypatch.setattr(scan_mod, "_wait_for_account_rate_limit", lambda *a, **kw: None)
    # 屏蔽真实 DB 写入（聚焦测试状态机、退避、跳过与断点续扫）
    monkeypatch.setattr(
        scan_mod,
        "upsert_drive_account_lsdir_items",
        lambda db, *, account_id, drive_type, parent_fid, parent_path, items, scanned_at: [
            {
                "fid": str(it["fid"]),
                "full_path": f"{parent_path.rstrip('/')}/{it['file_name']}",
                "is_dir": bool(it.get("dir")),
            }
            for it in items
        ],
    )

    # 2) 限流自动退避 + 自适应降速 + 单目录容错跳过
    attempts_by_fid: dict[str, int] = {}

    class _RateLimitAdapter:
        def get_fids(self, paths):
            return [{"file_path": "/媒体库", "fid": "fid_root"}]

        def ls_dir(self, fid, max_items=0):
            attempts_by_fid[fid] = attempts_by_fid.get(fid, 0) + 1
            if fid == "fid_root":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "fid_rl", "file_name": "限流恢复目录", "dir": True},
                            {"fid": "fid_bad", "file_name": "损坏目录", "dir": True},
                            {"fid": "fid_ok", "file_name": "正常目录", "dir": True},
                        ]
                    },
                }
            if fid == "fid_rl":
                if attempts_by_fid[fid] == 1:
                    raise RuntimeError("HTTP 429 Too Many Requests 操作过于频繁")
                return {"code": 0, "data": {"list": [{"fid": "f1", "file_name": "a.mkv", "dir": False}]}}
            if fid == "fid_bad":
                raise RuntimeError("unknown dir error")
            return {"code": 0, "data": {"list": [{"fid": "f2", "file_name": "b.mkv", "dir": False}]}}

    scope = {
        "cache_base_path": "/媒体库",
        "cache_base_paths": ["/媒体库"],
        "lsdir_signature": "77:115:/媒体库",
        "static_signature": None,
    }
    st_rl = scan_mod._refresh_account_paths(
        account_id=77,
        drive_type="115",
        adapter=_RateLimitAdapter(),
        target_paths=[scan_mod.TargetPathSpec(full_path="/媒体库", recursive=True)],
        lsdir_scope=scope,
    )
    assert st_rl.rate_limited_events >= 1
    assert st_rl.final_rps < 0.5  # 自适应降速生效（0.5 -> 0.25）
    assert st_rl.failed_dirs == 1  # 损坏目录被容错跳过，其余 3 个目录正常完成
    assert st_rl.scanned_dirs == 3
    assert attempts_by_fid["fid_ok"] == 1

    # 3) Checkpoint 断点续扫：中途 401 中断落盘断点，恢复后跳过已扫目录直接续扫
    state_mod.clear_lsdir_scan_state(88, "115")
    called_fids_run1: list[str] = []
    called_fids_run2: list[str] = []
    fail_on_dir2 = True

    class _ResumeAdapter:
        def get_fids(self, paths):
            return [{"file_path": "/媒体库", "fid": "r0"}]

        def ls_dir(self, fid, max_items=0):
            (called_fids_run1 if fail_on_dir2 else called_fids_run2).append(fid)
            if fid == "r0":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "d1", "file_name": "剧A", "dir": True},
                            {"fid": "d2", "file_name": "剧B", "dir": True},
                        ]
                    },
                }
            if fid == "d2" and fail_on_dir2:
                raise RuntimeError("HTTP 401 cookie已失效")
            return {"code": 0, "data": {"list": [{"fid": f"v_{fid}", "file_name": f"{fid}.mkv", "dir": False}]}}

    scope_resume = {
        "cache_base_path": "/媒体库",
        "cache_base_paths": ["/媒体库"],
        "lsdir_signature": "88:115:/媒体库",
        "static_signature": None,
    }
    with pytest.raises(scan_mod.DirectoryScanError):
        scan_mod._refresh_account_paths(
            account_id=88,
            drive_type="115",
            adapter=_ResumeAdapter(),
            target_paths=[scan_mod.TargetPathSpec(full_path="/媒体库", recursive=True)],
            lsdir_scope=scope_resume,
        )
    assert called_fids_run1 == ["r0", "d1", "d2"]
    cp = state_mod.load_lsdir_scan_checkpoint(88, "115", base_path="/媒体库", signature="88:115:/媒体库")
    assert cp is not None and len(cp["pending_queue"]) == 1 and cp["pending_queue"][0]["fid"] == "d2"

    # 修复 Cookie 后重新扫盘：从断点续扫，不重复请求 r0 / d1
    fail_on_dir2 = False
    st_resumed = scan_mod._refresh_account_paths(
        account_id=88,
        drive_type="115",
        adapter=_ResumeAdapter(),
        target_paths=[scan_mod.TargetPathSpec(full_path="/媒体库", recursive=True)],
        lsdir_scope=scope_resume,
    )
    assert st_resumed.resumed_from_checkpoint is True
    assert called_fids_run2 == ["d2"]
    assert state_mod.load_lsdir_scan_checkpoint(88, "115", base_path="/媒体库", signature="88:115:/媒体库") is None

    # 4) 半截刷新强制禁删孤儿 STRM 保护
    strm_root = tmp_path / "strm_out"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda db, *, mode=None: {
            "strm_enabled": True,
            "strm_mode": mode or "auto",
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
        },
    )
    monkeypatch.setattr(
        dl302_strm,
        "ensure_strm_prefix_url",
        lambda db, request=None, *, persist_if_empty=True: "http://127.0.0.1:5116",
    )
    acc = DriveAccount(
        name="strm-guard-115",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"302_path": ["/媒体库"]}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        priority=10,
    )
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            fid="v1",
            parent_fid="p1",
            full_path="/媒体库/电影/A.mkv",
            name="A.mkv",
            is_dir=False,
            size=1024,
        )
    )
    db_session.commit()

    # 预置一个旧 .strm（假设在未扫到的子目录中）
    legacy_strm = strm_root / "电影" / "B.strm"
    legacy_strm.parent.mkdir(parents=True, exist_ok=True)
    legacy_strm.write_text("http://127.0.0.1:5116/dl2/115/%E7%94%B5%E5%BD%B1/B.mkv", encoding="utf-8")

    # 模拟前置刷新扫出 1 个目录但有 1 个子目录失败（failed_dirs=1）
    monkeypatch.setattr(
        scan_mod,
        "refresh_drive_account_lsdir_paths",
        lambda *a, **kw: scan_mod.ScanStats(scanned_dirs=1, cached_items=1, failed_dirs=1),
    )
    res_sync = dl302_strm.run_strm_sync(
        db_session,
        mode="full",
        account_ids=[acc.id],
        prune_orphans=True,
        refresh_first=True,
        dry_run=False,
    )
    assert res_sync["ok"] is True
    assert res_sync["prune_orphans"] is False
    assert res_sync["prune_downgraded_reason"] == "partial_refresh_incomplete"
    assert res_sync["pruned"] == 0
    assert legacy_strm.exists()  # 旧 .strm 被保护，未被误删
    assert (strm_root / "电影" / "A.strm").exists()


def test_d28_d29_d25_d26_d27_d30_all_six_defects(db_session, tmp_path, monkeypatch):
    """一次性严格锁死 v2.36.4 核验包全部 6 条缺陷（按优先级 D-28, D-25, D-29, D-26, D-27, D-30）。"""
    import json
    from unittest.mock import MagicMock, patch

    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import (
        cas_rapid_upload,
        dl302_strm,
        drive_account_lsdir_scan as scan_mod,
        drive_account_lsdir_static_state as state_mod,
        native_cas,
        resource_search,
        resource_search_providers as rsp,
    )

    # ===== 1. D-28 (P1): CAS 哈希跨账号复用严格防张冠李戴 =====
    monkeypatch.setattr(native_cas, "_resolve_store_db_path", lambda: tmp_path / "dl302_d28.db")

    h1 = cas_rapid_upload.FileHashes(
        size=104857600,
        md5="1" * 32,
        sha1="a" * 40,
        sha256="b" * 64,
        pre_sha1="c" * 40,
        pre_md5="11" * 16,
        slice_md5="1" * 32,
    )
    h2 = cas_rapid_upload.FileHashes(
        size=104857600,
        md5="2" * 32,
        sha1="d" * 40,
        sha256="e" * 64,
        pre_sha1="f" * 40,
        pre_md5="22" * 16,
        slice_md5="2" * 32,
    )
    native_cas.save_cached_hashes(10, "/媒体库/剧A/S01E01.mkv", "f10", h1)
    native_cas.save_cached_hashes(11, "/媒体库/剧B/S01E01.mkv", "f11", h2)

    # (1a) 同 size、不同路径、同末级文件名 -> 跨账号不再命中
    got_other, src_other = native_cas.lookup_cached_hashes_with_source(
        99, "/媒体库/剧C/S01E01.mkv", "f99", 104857600, allow_cross_account=True, strict_cross_account=False
    )
    assert got_other is None and src_other == "missing"

    # (1b) 严格模式（写 .cas / 秒传）未提供校验指纹 -> 不盲目跨账号复用
    assert native_cas.lookup_cached_hashes(99, "/媒体库/剧A/S01E01.mkv", "f99", 104857600) is None

    # (1c) 同路径同 size 提供错误 expected_md5 -> 拒绝复用
    assert (
        native_cas.lookup_cached_hashes(99, "/媒体库/剧A/S01E01.mkv", "f99", 104857600, expected_md5="9" * 32)
        is None
    )

    # (1d) 同路径同 size 存在多版本 MD5 冲突 -> 即使非严格只读模式也绝不盲目复用
    native_cas.save_cached_hashes(12, "/媒体库/剧A/S01E01.mkv", "f12", h2)
    got_conflict, src_conflict = native_cas.lookup_cached_hashes_with_source(
        99, "/媒体库/剧A/S01E01.mkv", "f99", 104857600, allow_cross_account=True, strict_cross_account=False
    )
    assert got_conflict is None and src_conflict == "missing"

    # (1e) 同路径同 size 提供匹配 expected_pre_md5 -> 安全复用并标 cross_account_verified
    got_ok, src_ok = native_cas.lookup_cached_hashes_with_source(
        99,
        "/媒体库/剧A/S01E01.mkv",
        "f99",
        104857600,
        allow_cross_account=True,
        strict_cross_account=True,
        expected_pre_md5=h1.pre_md5,
    )
    assert got_ok is not None and got_ok.md5 == h1.md5 and src_ok == "cross_account_verified"

    # ===== 2. D-29 (P2): dedupe 默认 strict_hash=True，无 md5 不复用 =====
    hashes_d29 = cas_rapid_upload.FileHashes(
        size=522285860,
        md5="a" * 32,
        sha1="b" * 40,
        sha256="c" * 64,
        pre_sha1="d" * 40,
        pre_md5="e" * 32,
        slice_md5="a" * 32,
    )
    # 2a) 有 md5 且不一致 -> 不复用
    ad_diff = MagicMock()
    ad_diff.get_fids.return_value = [{"fid": "fid-diff", "file_name": "ep.mkv", "size": 522285860, "md5": "f" * 32}]
    with patch.object(cas_rapid_upload, "_rapid_quark_like", return_value=cas_rapid_upload.RapidUploadResult(drive_type="quark", matched=False, reason="probe")) as m_diff:
        r_diff = cas_rapid_upload.attempt_rapid_upload(ad_diff, "quark", parent_path="/cas", file_name="ep.mkv", hashes=hashes_d29, dedupe=True)
    assert r_diff.reused is False and m_diff.call_count == 1

    # 2b) 有 md5 且一致 -> 复用
    ad_same = MagicMock()
    ad_same.get_fids.return_value = [{"fid": "fid-same", "file_name": "ep.mkv", "size": 522285860, "md5": "a" * 32}]
    with patch.object(cas_rapid_upload, "_rapid_quark_like") as m_same:
        r_same = cas_rapid_upload.attempt_rapid_upload(ad_same, "quark", parent_path="/cas", file_name="ep.mkv", hashes=hashes_d29, dedupe=True)
    assert r_same.reused is True and r_same.file_id == "fid-same" and m_same.call_count == 0

    # 2c) 上游无 md5 -> 默认 dedupe_strict=True 不复用，走真秒传
    ad_nomd5 = MagicMock()
    ad_nomd5.get_fids.return_value = [{"fid": "fid-nomd5", "file_name": "ep.mkv", "size": 522285860}]
    with patch.object(cas_rapid_upload, "_rapid_quark_like", return_value=cas_rapid_upload.RapidUploadResult(drive_type="quark", matched=False, reason="probe")) as m_nomd5:
        r_nomd5 = cas_rapid_upload.attempt_rapid_upload(ad_nomd5, "quark", parent_path="/cas", file_name="ep.mkv", hashes=hashes_d29, dedupe=True)
    assert r_nomd5.reused is False and m_nomd5.call_count == 1

    # ===== 3. D-25 (P2): refresh_first=False + full + prune_orphans=True 必须强制禁删 =====
    strm_root = tmp_path / "strm_d25"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda db, *, mode=None: {
            "strm_enabled": True,
            "strm_mode": mode or "auto",
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
        },
    )
    monkeypatch.setattr(
        dl302_strm,
        "ensure_strm_prefix_url",
        lambda db, request=None, *, persist_if_empty=True: "http://127.0.0.1:5116",
    )
    acc_d25 = DriveAccount(
        name="d25-115",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"302_path": ["/媒体库"]}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        priority=10,
    )
    db_session.add(acc_d25)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_d25.id,
            drive_type="115",
            fid="d25_v1",
            parent_fid="p1",
            full_path="/媒体库/电影/Keep.mkv",
            name="Keep.mkv",
            is_dir=False,
            size=2048,
        )
    )
    db_session.commit()
    old_strm = strm_root / "电影" / "OldOrphan.strm"
    old_strm.parent.mkdir(parents=True, exist_ok=True)
    old_strm.write_text("http://127.0.0.1:5116/dl2/115/%E7%94%B5%E5%BD%B1/OldOrphan.mkv", encoding="utf-8")
    manifest_d25 = strm_root / f"{dl302_strm._MANIFEST_PREFIX}auto.json"
    manifest_d25.write_text('["电影/OldOrphan.strm"]', encoding="utf-8")

    # 3a) refresh_first=False + full + prune_orphans=True -> 强制降级 stale_cache_without_refresh
    res_no_ref = dl302_strm.run_strm_sync(
        db_session,
        mode="full",
        account_ids=[acc_d25.id],
        prune_orphans=True,
        refresh_first=False,
        dry_run=False,
    )
    assert res_no_ref["ok"] is True
    assert res_no_ref["prune_orphans"] is False
    assert res_no_ref["prune_downgraded_reason"] == "stale_cache_without_refresh"
    assert res_no_ref["pruned"] == 0
    assert old_strm.exists()

    # 3b) refresh_first=True 且刷新报异常 -> 降级 partial_refresh_incomplete 且 skipped_orphans > 0
    call_cnt = {"n": 0}

    def _boom_refresh(*a, **kw):
        call_cnt["n"] += 1
        return scan_mod.ScanStats(scanned_dirs=1, cached_items=1, failed_dirs=2)

    monkeypatch.setattr(scan_mod, "refresh_drive_account_lsdir_paths", _boom_refresh)
    res_err_ref = dl302_strm.run_strm_sync(
        db_session,
        mode="full",
        account_ids=[acc_d25.id],
        prune_orphans=True,
        refresh_first=True,
        dry_run=False,
    )
    assert res_err_ref["prune_orphans"] is False
    assert res_err_ref["prune_downgraded_reason"] == "partial_refresh_incomplete"
    assert res_err_ref["skipped_orphans"] >= 1
    assert old_strm.exists()

    # ===== 4. D-26 (P3): Checkpoint 25,000 visited_keys 分片落盘完整还原 =====
    monkeypatch.setattr(state_mod, "_resolve_drive_account_lsdir_state_base_dir", lambda: str(tmp_path / "cp_cache"))
    big_visited = [[f"fid_{i}", False] for i in range(25000)]
    state_mod.mark_lsdir_scan_running(303, "115", base_path="/媒体库", signature="303:115:/媒体库")
    state_mod.save_lsdir_scan_checkpoint(
        303,
        "115",
        base_path="/媒体库",
        signature="303:115:/媒体库",
        pending_queue=[{"fid": "next_1", "full_path": "/媒体库/Next", "recursive": True, "is_static": False, "excluded_subtrees": []}],
        visited_keys=big_visited,
        scanned_dirs=25000,
        cached_items=120000,
    )
    loaded_cp = state_mod.load_lsdir_scan_checkpoint(303, "115", base_path="/媒体库", signature="303:115:/媒体库")
    assert loaded_cp is not None
    assert loaded_cp["visited_total"] == 25000
    assert loaded_cp["truncated"] is False
    assert len(loaded_cp["visited_keys"]) == 25000
    assert len(loaded_cp["visited_shards"]) == 3  # 10k + 10k + 5k
    # 完成后自动清理全部分片
    state_mod.mark_lsdir_scan_completed(303, "115", base_path="/媒体库", signature="303:115:/媒体库")
    assert state_mod.load_lsdir_scan_checkpoint(303, "115", base_path="/媒体库", signature="303:115:/媒体库") is None

    # ===== 5 & 6. D-27 (default vs explicit []) + D-30 (force=true 旁路) =====
    resource_search.clear_suggestions_cache()
    resource_search.reset_search_circuit_breakers()
    for k in ("net", "cloudsaver", "pansou", "re0", "torznab", "magnet_rss"):
        resource_search.update_source(db_session, k, {"enabled": False})
    resource_search.update_source(db_session, "juying", {"enabled": True, "token": "jy_d27_key", "reset_drive_scopes": True})
    db_session.commit()

    # D-27: default 状态区分
    srcs_def = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert srcs_def["juying"]["drive_scopes"] == ["115", "magnet"]
    assert srcs_def["juying"]["default_drive_scopes"] == ["115", "magnet"]
    assert srcs_def["juying"]["drive_scopes_source"] == "default"

    acc_qk = DriveAccount(name="d30-quark", drive_type="quark", cookie="k=v", enabled=True, runtime_status="active", priority=5)
    db_session.add(acc_qk)
    db_session.commit()

    jy_calls = {"n": 0}

    def _spy_jy_d30(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        jy_calls["n"] += 1
        return rsp.ProviderResult(
            items=[{"taskname": f"{keyword} 夸克", "shareurl": "https://pan.quark.cn/s/d30qk", "drive_type": "quark"}]
        )

    monkeypatch.setattr(rsp.JuyingProvider, "search", _spy_jy_d30)

    # D-30: 显式点名 juying + drive_type="quark"，默认跳过且提示含 force=true
    items_skip, _, msg_skip = resource_search.fetch_task_suggestions(
        db_session, "三体", 0, drive_type="quark", sources=["juying"], refresh=True, force=False
    )
    assert items_skip == [] and jy_calls["n"] == 0
    assert msg_skip and "仅适用" in msg_skip and "force=true" in msg_skip

    # D-30: 带 force=True 豁免作用域并真的发起请求
    items_force, _, _ = resource_search.fetch_task_suggestions(
        db_session, "三体", 0, drive_type="quark", sources=["juying"], refresh=True, force=True
    )
    assert jy_calls["n"] == 1 and len(items_force) == 1

    # D-27: 显式清空 drive_scopes=[] -> drive_scopes_source=="explicit" 且不短路；reset_drive_scopes=True 恢复 default
    resource_search.update_source(db_session, "juying", {"drive_scopes": []})
    db_session.commit()
    srcs_exp = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert srcs_exp["juying"]["drive_scopes"] == []
    assert srcs_exp["juying"]["drive_scopes_source"] == "explicit"
    jy_calls["n"] = 0
    items_exp, _, _ = resource_search.fetch_task_suggestions(
        db_session, "三体", 0, drive_type="quark", sources=["juying"], refresh=True, force=False
    )
    assert jy_calls["n"] == 1 and len(items_exp) == 1

    resource_search.update_source(db_session, "juying", {"reset_drive_scopes": True})
    db_session.commit()
    srcs_rst = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert srcs_rst["juying"]["drive_scopes"] == ["115", "magnet"]
    assert srcs_rst["juying"]["drive_scopes_source"] == "default"


def test_direct_scan_is_complete_hash_confidence_and_force_cache_isolation(db_session, tmp_path, monkeypatch):
    """D-31 补充直接单测：scan_is_complete() 全分支、rapid-dry-run hash_confidence 三态与抽样核验、force 缓存隔离。"""
    import json
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import (
        cas_rapid_upload,
        dl2_redirect,
        drive_account_lsdir_scan as scan_mod,
        drive_account_lsdir_static_state as state_mod,
        native_cas,
        resource_search,
        resource_search_providers as rsp,
    )

    # 1) scan_is_complete() 直接单测（全部 5 种分支）
    monkeypatch.setattr(state_mod, "_resolve_drive_account_lsdir_state_base_dir", lambda: str(tmp_path / "sic_cache"))
    assert scan_mod.scan_is_complete(scan_mod.ScanStats(scanned_dirs=5, failed_dirs=0)) is True
    assert scan_mod.scan_is_complete(scan_mod.ScanStats(scanned_dirs=5, failed_dirs=1)) is False
    assert scan_mod.scan_is_complete(refresh_errors=["boom"]) is False

    state_mod.mark_lsdir_scan_running(404, "115", base_path="/媒体库", signature="404:115:/媒体库")
    assert scan_mod.scan_is_complete(account_id=404, drive_type="115") is False
    state_mod.mark_lsdir_scan_failed(404, "115", base_path="/媒体库", signature="404:115:/媒体库", error="429")
    assert scan_mod.scan_is_complete(account_id=404, drive_type="115") is False
    state_mod.mark_lsdir_scan_completed(404, "115", base_path="/媒体库", signature="404:115:/媒体库")
    assert scan_mod.scan_is_complete(account_id=404, drive_type="115") is True

    # 2) rapid-dry-run hash_confidence 三态（none / low / high 含跨账号抽样核验）
    monkeypatch.setattr(native_cas, "_resolve_store_db_path", lambda: tmp_path / "dl302_hc.db")
    acc_src = DriveAccount(
        name="hc-quark",
        drive_type="quark",
        cookie="k=v",
        config_json=json.dumps({"302_path": ["/媒体库"]}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc_src)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_src.id,
            drive_type="quark",
            fid="hc_f1",
            parent_fid="p0",
            full_path="/媒体库/电影/Sample.mkv",
            name="Sample.mkv",
            is_dir=False,
            size=999999,
        )
    )
    db_session.commit()

    # 2a) 无缓存 -> hash_confidence="none"
    r_none = native_cas.dry_run_native_cas_rapid_probe(
        db_session, account=acc_src, file_path="/媒体库/电影/Sample.mkv", allow_stream_hash=False
    )
    assert r_none["hash_source"] == "missing" and r_none["hash_confidence"] == "none"

    # 2b) 写入另一个账号的同路径同体积缓存 -> allow_stream_hash=False 时返回 low
    h_cross = cas_rapid_upload.FileHashes(
        size=999999, md5="a" * 32, sha1="b" * 40, sha256="c" * 64, pre_sha1="d" * 40, pre_md5="e" * 32, slice_md5="a" * 32
    )
    native_cas.save_cached_hashes(acc_src.id + 50, "/媒体库/电影/Sample.mkv", "other_f", h_cross)
    r_low = native_cas.dry_run_native_cas_rapid_probe(
        db_session, account=acc_src, file_path="/媒体库/电影/Sample.mkv", allow_stream_hash=False
    )
    assert r_low["hash_source"] == "cross_account_cache" and r_low["hash_confidence"] == "low"

    # 2c) allow_stream_hash=True 且前 128 KiB pre_md5 抽样一致 -> 升级为 cross_account_verified + high
    monkeypatch.setattr(
        dl2_redirect,
        "resolve_direct_link",
        lambda db, dk, rp: dl2_redirect.DirectLink(
            url="https://example.invalid/sample.mkv",
            fid="hc_f1",
            account_name="hc-quark",
            mode="proxy",
            upstream_headers=(),
            account_id=acc_src.id,
        ),
    )
    monkeypatch.setattr(native_cas, "_verify_pre_md5_sample", lambda url, hdrs, want: True)
    r_verified = native_cas.dry_run_native_cas_rapid_probe(
        db_session, account=acc_src, file_path="/媒体库/电影/Sample.mkv", allow_stream_hash=True
    )
    assert r_verified["hash_source"] == "cross_account_verified" and r_verified["hash_confidence"] == "high"

    # 3) force=False 与 force=True 的 300s 内存缓存严格隔离（不带 refresh=True 也不串缓存）
    resource_search.clear_suggestions_cache()
    resource_search.reset_search_circuit_breakers()
    for k in ("net", "cloudsaver", "pansou", "re0", "torznab", "magnet_rss"):
        resource_search.update_source(db_session, k, {"enabled": False})
    resource_search.update_source(db_session, "juying", {"enabled": True, "token": "jy_fc", "reset_drive_scopes": True})
    db_session.commit()

    hits = {"n": 0}

    def _spy_fc(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
        hits["n"] += 1
        return rsp.ProviderResult(
            items=[{"taskname": f"{keyword} qk", "shareurl": "https://pan.quark.cn/s/fc123", "drive_type": "quark"}]
        )

    monkeypatch.setattr(rsp.JuyingProvider, "search", _spy_fc)
    # 首次 force=False 写入跳过缓存
    it0, _, _ = resource_search.fetch_task_suggestions(
        db_session, "黑客帝国", 0, drive_type="quark", sources=["juying"], refresh=False, force=False
    )
    assert it0 == [] and hits["n"] == 0
    # 紧接着不传 refresh，直接 force=True -> 必须穿透缓存真的调用一次 Provider
    it1, _, _ = resource_search.fetch_task_suggestions(
        db_session, "黑客帝国", 0, drive_type="quark", sources=["juying"], refresh=False, force=True
    )
    assert hits["n"] == 1 and len(it1) == 1
