"""v2.37.0 回归测试：覆盖 D-43 / D-41 / D-42 / D-37 / D-38 / D-40 / D-44 与 overview dl2 统计。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import ApiError
from app.extensions.adapters.aliyun_adapter import AliyunAdapter
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.extensions.runtime.sync_executor_dl302 import Dl302SyncExecutor
from app.models.category_rule import CategoryRule
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.sync_task import SyncTask
from app.services import cloud115_upload, dl302_strm, drive_trash, library_migrate
from app.services.dl302_settings import serialize_dl302_config_kv
from app.services.monitor_organize import applier, classify


# ---------------------------------------------------------------- D-43: 115 & Aliyun move_files + 移动后核验


def test_d43_cloud115_move_files_calls_real_endpoint():
    adapter = Cloud115Adapter(cookie="UID=123;CID=456;SEID=789", no_login=True)
    captured = {}

    def _fake_request(session, method, url, data=None, timeout=15, **kw):
        captured["method"] = method
        captured["url"] = url
        captured["data"] = data
        resp = MagicMock()
        resp.json.return_value = {"state": True, "error": ""}
        return resp

    adapter._request = _fake_request  # type: ignore[method-assign]
    res = adapter.move_files(["fid_a", "fid_b"], "pid_target")
    assert res["code"] == 0
    assert captured["method"] == "POST"
    assert captured["url"] == "https://webapi.115.com/files/move"
    assert captured["data"] == {"pid": "pid_target", "fid[0]": "fid_a", "fid[1]": "fid_b"}

    # 失败响应必须返回 code=1
    def _fake_fail(session, method, url, data=None, timeout=15, **kw):
        resp = MagicMock()
        resp.json.return_value = {"state": False, "error": "目录不存在", "errno": 99}
        return resp

    adapter._request = _fake_fail  # type: ignore[method-assign]
    res_fail = adapter.move_files(["fid_a"], "pid_missing")
    assert res_fail["code"] == 1
    assert "目录不存在" in res_fail["message"]

    # 空参数拒绝，不假成功
    assert adapter.move_files([], "pid_target")["code"] == 1
    assert adapter.move_files(["fid_a"], "")["code"] == 1


def test_d43_aliyun_move_files_calls_batch_move():
    adapter = AliyunAdapter(cookie="", no_login=True)
    adapter._ensure_token_valid = lambda: True  # type: ignore[method-assign]
    adapter._token = SimpleNamespace(default_drive_id="drive_01")  # type: ignore[assignment]
    called = {}

    def _fake_req(method, url, body=None, **kw):
        called["method"] = method
        called["url"] = url
        called["body"] = body
        return MagicMock()

    adapter._request = _fake_req  # type: ignore[method-assign]
    adapter._check_response = lambda _r: {"responses": [{"id": "f1", "status": 200}]}  # type: ignore[method-assign]
    res = adapter.move_files(["f1"], "dir_2")
    assert res["code"] == 0
    assert called["body"]["requests"][0]["url"] == "/file/move"
    assert called["body"]["requests"][0]["body"]["to_parent_file_id"] == "dir_2"

    # 子项非 2xx 必须返回失败
    adapter._check_response = lambda _r: {
        "responses": [{"id": "f1", "status": 404, "body": {"code": "NotFound.File", "message": "not found"}}]
    }  # type: ignore[method-assign]
    assert adapter.move_files(["f1"], "dir_2")["code"] == 1


def test_d43_verify_move_landed_catches_fake_success():
    class _StubCloudAdapter(Cloud115Adapter):
        def __init__(self, target_items: list[dict]):
            super().__init__(cookie="UID=1;CID=2;SEID=3", no_login=True)
            self._target_items = target_items

        def ls_dir(self, pdir_fid="0", **kwargs):
            return {"code": 0, "data": {"list": list(self._target_items)}}

        def move_files(self, fids, to_pdir_fid):
            return {"code": 0, "message": "success"}

    # 假成功（目标目录空）必须被 verify_move_landed 拦住
    fake_empty = _StubCloudAdapter(target_items=[])
    ok, err = applier.verify_move_landed(
        fake_empty, "dir_dst", moved_fid="fid_99", expected_name="奥德赛.2026.mkv", retry_delay=0.0
    )
    assert ok is False
    assert "移动后核验失败" in err

    # 目标目录中能查到 fid 时通过
    real_moved = _StubCloudAdapter(target_items=[{"fid": "fid_99", "file_name": "奥德赛.2026.mkv", "dir": False}])
    ok2, err2 = applier.verify_move_landed(
        real_moved, "dir_dst", moved_fid="fid_99", expected_name="奥德赛.2026.mkv", retry_delay=0.0
    )
    assert ok2 is True
    assert err2 == ""


# ---------------------------------------------------------------- D-41 & D-42: STRM 子集 prune 保护 + sidecar 清理


def test_d41_strm_sync_account_ids_prune_never_deletes_other_accounts(db_session, tmp_path, monkeypatch):
    strm_root = tmp_path / "strm"
    strm_root.mkdir()

    setting = DL302Setting(
        config_kv=serialize_dl302_config_kv(
            {
                "StrmEnabled": "true",
                "StrmMode": "independent",
                "StrmLayout": "flat",
                "StrmRootDir": str(strm_root),
                "StrmPrefixURL": "http://127.0.0.1:5116",
                "Dl2StrmDrives": "cloud189,quark",
            }
        )
    )
    db_session.add(setting)

    acc_189 = DriveAccount(
        name="电信网盘",
        drive_type="cloud189",
        cookie="refresh_token=rt189;lsdir_cache_path=/媒体库;strm_scan_path=/媒体库",
        config_json=json.dumps({"refresh_token": "rt189", "lsdir_cache_path": "/媒体库", "strm_scan_path": "/媒体库"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        is_default=True,
    )
    acc_quark = DriveAccount(
        name="夸克",
        drive_type="quark",
        cookie="__puus=abc123",
        config_json=json.dumps({"cookie": "__puus=abc123", "lsdir_cache_path": "/媒体库", "strm_scan_path": "/媒体库"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
        is_default=False,
    )
    db_session.add_all([acc_189, acc_quark])
    db_session.flush()

    # 缓存中：189 仅有 keep_189.mkv；夸克有 dune2.mkv
    db_session.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc_189.id,
                drive_type="cloud189",
                parent_fid="p189",
                full_path="/媒体库/电影/keep_189.mkv",
                name="keep_189.mkv",
                fid="f189_1",
                is_dir=False,
                size=1024,
            ),
            DriveAccountLsdirCache(
                account_id=acc_quark.id,
                drive_type="quark",
                parent_fid="pq",
                full_path="/媒体库/电影/沙丘2.mkv",
                name="沙丘2.mkv",
                fid="fq_1",
                is_dir=False,
                size=2048,
            ),
        ]
    )
    db_session.commit()

    # 磁盘预先存在：189 正常文件、189 旧孤儿文件、夸克正常文件
    movie_dir = strm_root / "电影"
    movie_dir.mkdir(parents=True)
    (movie_dir / "keep_189.strm").write_text("http://127.0.0.1:5116/dl2/189/电影/keep_189.mkv", encoding="utf-8")
    (movie_dir / "old_189_orphan.strm").write_text("http://127.0.0.1:5116/dl2/189/电影/old_189_orphan.mkv", encoding="utf-8")
    (movie_dir / "沙丘2.strm").write_text("http://127.0.0.1:5116/dl2/quark/电影/沙丘2.mkv", encoding="utf-8")
    manifest = strm_root / f"{dl302_strm._MANIFEST_PREFIX}independent.json"
    manifest.write_text(
        json.dumps(["电影/keep_189.strm", "电影/old_189_orphan.strm", "电影/沙丘2.strm"], ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
        lambda *a, **kw: SimpleNamespace(scanned_dirs=1, cached_items=1, failed_dirs=0, interrupted=False),
    )
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.scan_is_complete",
        lambda *a, **kw: True,
    )

    res = dl302_strm.run_strm_sync(
        db_session,
        mode="full",
        account_ids=[acc_189.id],
        prune_orphans=True,
        refresh_first=True,
    )
    assert res["ok"] is True
    assert res["pruned"] == 1
    assert res["pruned_paths"] == ["电影/old_189_orphan.strm"]
    assert not (movie_dir / "old_189_orphan.strm").exists()
    assert (movie_dir / "keep_189.strm").exists()
    # 核心红线：夸克账号的 .strm 绝对不能被误删，且仍在 manifest 中！
    assert (movie_dir / "沙丘2.strm").exists()
    saved_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    assert "电影/沙丘2.strm" in saved_manifest
    assert "电影/keep_189.strm" in saved_manifest
    assert "电影/old_189_orphan.strm" not in saved_manifest


def test_d42_prune_cleans_orphan_artwork_sidecars_but_keeps_active_show(tmp_path):
    root = tmp_path / "strm"
    # 1. 空剧目录（仅剩被删的 1 集 + tvshow.nfo / poster.jpg / fanart.jpg / -thumb.jpg）
    dead_show = root / "电视剧" / "旧剧 (2025)"
    dead_season = dead_show / "Season 01"
    dead_season.mkdir(parents=True)
    (dead_season / "S01E01.strm").write_text("http://127.0.0.1/dl2/189/a.mkv", encoding="utf-8")
    (dead_season / "S01E01.nfo").write_text("<episodedetails/>", encoding="utf-8")
    (dead_season / "S01E01-thumb.jpg").write_bytes(b"jpg")
    (dead_season / "season.nfo").write_text("<season/>", encoding="utf-8")
    (dead_show / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
    (dead_show / "poster.jpg").write_bytes(b"poster")
    (dead_show / "fanart.jpg").write_bytes(b"fanart")
    (dead_show / "season01-poster.jpg").write_bytes(b"sp")

    # 2. 仍在播剧目录（删 S01E01 但保留 S01E02，目录级 poster.jpg / tvshow.nfo 必须保留）
    alive_show = root / "电视剧" / "新剧 (2026)"
    alive_show.mkdir(parents=True)
    (alive_show / "S01E01.strm").write_text("http://127.0.0.1/dl2/189/b1.mkv", encoding="utf-8")
    (alive_show / "S01E01-thumb.jpg").write_bytes(b"thumb1")
    (alive_show / "S01E02.strm").write_text("http://127.0.0.1/dl2/189/b2.mkv", encoding="utf-8")
    (alive_show / "poster.jpg").write_bytes(b"keep-poster")
    (alive_show / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
    (root / f"{dl302_strm._MANIFEST_PREFIX}independent.json").write_text(
        json.dumps(
            [
                "电视剧/旧剧 (2025)/Season 01/S01E01.strm",
                "电视剧/新剧 (2026)/S01E01.strm",
                "电视剧/新剧 (2026)/S01E02.strm",
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    stats = dl302_strm._write_strm_files(
        root_dir=str(root),
        mode="independent",
        tree={"电视剧/新剧 (2026)/S01E02.strm": "http://127.0.0.1/dl2/189/b2.mkv"},
        prune_orphans=True,
    )
    assert stats["removed_files"] == 2
    assert stats["removed_sidecars"] >= 6
    # 旧剧整个空壳目录连带 poster/fanart/tvshow.nfo 已被清空
    assert not dead_show.exists()
    # 新剧被删集的同名 thumb 已清理，但剧集目录的 poster.jpg / tvshow.nfo / S01E02.strm 完整保留
    assert not (alive_show / "S01E01.strm").exists()
    assert not (alive_show / "S01E01-thumb.jpg").exists()
    assert (alive_show / "S01E02.strm").exists()
    assert (alive_show / "poster.jpg").exists()
    assert (alive_show / "tvshow.nfo").exists()


# ---------------------------------------------------------------- D-37 & D-38: 115 上传器 + 跨盘错误码映射


def test_d37_ecdh115_cipher_and_lz4_block():
    cipher = cloud115_upload.Ecdh115Cipher()
    token = cipher.encode_token(1700000000)
    assert isinstance(token, str) and len(token) >= 60

    # 测试纯 Python LZ4 解压（纯 literal + 重复回溯 match）
    # token = (4 << 4) | 0 -> 4 literals "abcd", offset=4, match_len=4 => "abcdabcd"
    lz4_payload = bytes([0x40]) + b"abcd" + bytes([0x04, 0x00])
    assert cloud115_upload._lz4_decompress_block(lz4_payload) == b"abcdabcd"

    # 加密/解密闭环
    raw_block = bytes([len(lz4_payload) & 0xFF, (len(lz4_payload) >> 8) & 0xFF]) + lz4_payload
    enc = cipher.encrypt(raw_block)
    assert cipher.decrypt(enc) == b"abcdabcd"


def test_d37_cloud115_upload_stream_rapid_and_oss_put(monkeypatch):
    adapter = Cloud115Adapter(cookie="UID=100;CID=200;SEID=300", no_login=True)
    payload = b"hello 115 cloud upload test data!"
    sha1_hex = hashlib.sha1(payload).hexdigest().upper()

    # 1. 秒传命中（status=2）
    monkeypatch.setattr(
        cloud115_upload,
        "init_upload",
        lambda *a, **kw: {"status": 2, "fileid": "fid_rapid_1", "pickcode": "pc1"},
    )
    res_rapid = cloud115_upload.upload_stream(
        adapter,
        parent_folder_id="dir_1",
        file_name="demo.mkv",
        file_size=len(payload),
        stream=[payload],
    )
    assert res_rapid["ok"] is True
    assert res_rapid["rapid"] is True
    assert res_rapid["sha1"] == sha1_hex

    # 2. 未命中秒传（status=1）走 OSS PutObject + x-oss-callback
    monkeypatch.setattr(
        cloud115_upload,
        "init_upload",
        lambda *a, **kw: {
            "status": 1,
            "bucket": "fhnfile",
            "object": "obj/test.mkv",
            "callback": {"callback": '{"callbackUrl":"https://115.com/cb"}', "callback_var": '{"x:user":"100"}'},
        },
    )
    monkeypatch.setattr(
        cloud115_upload,
        "get_oss_token",
        lambda *a, **kw: {
            "AccessKeyID": "ak_test",
            "AccessKeySecret": "sk_test",
            "SecurityToken": "sts_test",
            "Expiration": "",
        },
    )
    monkeypatch.setattr(cloud115_upload, "get_oss_endpoint", lambda *a, **kw: "cn-shenzhen.oss.aliyuncs.com")

    oss_calls = []

    def _fake_put(url, data=None, headers=None, timeout=120):
        oss_calls.append({"url": url, "len": len(data or b""), "headers": dict(headers or {})})
        r = MagicMock()
        r.status_code = 200
        r.text = json.dumps({"state": True, "data": {"file_id": "fid_oss_9", "pick_code": "pc9", "sha1": sha1_hex}})
        return r

    monkeypatch.setattr(cloud115_upload.requests, "put", _fake_put)
    res_oss = cloud115_upload.upload_stream(
        adapter,
        parent_folder_id="dir_1",
        file_name="demo.mkv",
        file_size=len(payload),
        stream=[payload],
    )
    assert res_oss["ok"] is True
    assert res_oss["rapid"] is False
    assert res_oss["file_id"] == "fid_oss_9"
    assert len(oss_calls) == 1
    assert oss_calls[0]["url"] == "https://fhnfile.cn-shenzhen.oss.aliyuncs.com/obj/test.mkv"
    assert oss_calls[0]["headers"]["Authorization"].startswith("OSS ak_test:")
    assert "x-oss-callback" in oss_calls[0]["headers"]
    assert "x-oss-callback-var" in oss_calls[0]["headers"]
    assert oss_calls[0]["headers"]["x-oss-security-token"] == "sts_test"


def test_d38_migrate_dl302_and_sync_unsupported_return_structured_400(db_session, monkeypatch):
    acc_189 = DriveAccount(
        name="电信A",
        drive_type="cloud189",
        cookie="refresh_token=rt;lsdir_cache_path=/媒体库",
        config_json=json.dumps({"refresh_token": "rt", "lsdir_cache_path": "/媒体库"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
    )
    acc_quark = DriveAccount(
        name="夸克B",
        drive_type="quark",
        cookie="__puus=ok",
        config_json=json.dumps({"cookie": "__puus=ok", "lsdir_cache_path": "/媒体库"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
    )
    db_session.add_all([acc_189, acc_quark])
    db_session.commit()

    # 1. library_migrate 传 transfer_backend=dl302 返回 400 MIGRATE_BACKEND_UNAVAILABLE
    monkeypatch.setattr(
        library_migrate,
        "preflight",
        lambda *a, **kw: {
            "ok": True,
            "scope": "work",
            "src_account": "电信A",
            "dst_account": "夸克B",
            "src_path": "/媒体库/电影/测试 (2026)",
            "dst_path": "/媒体库/电影/测试 (2026)",
            "src_files": 1,
            "src_bytes": 100,
            "dst_exists": False,
            "conflict_policy": "skip",
            "allowed": True,
            "reason": None,
        },
    )
    with pytest.raises(ApiError) as exc_mig:
        library_migrate.submit(
            db_session,
            work_path="/媒体库/电影/测试 (2026)",
            src_account_name="电信A",
            dst_account_name="夸克B",
            transfer_backend="dl302",
            dry_run=False,
        )
    assert exc_mig.value.code == "MIGRATE_BACKEND_UNAVAILABLE"
    assert exc_mig.value.http_status == 400

    # 2. sync_executor_dl302 目标为夸克时返回 400 SYNC_BACKEND_UNAVAILABLE（绝不漏 500 RuntimeError）
    task = SyncTask(
        uid="sync_test_d38",
        name="189到夸克",
        enabled=True,
        source_type="netdisk",
        source_path="/媒体库/电影",
        source_account_id=acc_189.id,
        target_type="netdisk",
        target_path="/媒体库/电影",
        target_account_id=acc_quark.id,
        mode="one_way",
        strategy_json="{}",
    )
    db_session.add(task)
    db_session.commit()

    executor = Dl302SyncExecutor(db_session)
    monkeypatch.setattr(executor, "_read_with_session", lambda loader: loader(db_session))
    monkeypatch.setattr(executor, "_write_with_session", lambda writer: (writer(db_session), db_session.commit())[0])
    monkeypatch.setattr(executor, "_refresh_netdisk_endpoints_if_needed", lambda **kw: None)
    monkeypatch.setattr("app.extensions.runtime.sync_executor_dl302.send_sync_execution_notification", lambda *a, **kw: None)
    with pytest.raises(ApiError) as exc_sync:
        executor.run_sync_task(task)
    assert exc_sync.value.code == "SYNC_BACKEND_UNAVAILABLE"
    assert exc_sync.value.http_status == 400


# ---------------------------------------------------------------- D-40: 路径先验跳过兜底/未分类规则


def test_d40_path_prior_skips_fallback_and_uncategorized():
    rules = [
        CategoryRule(id=1, media_type="tv", name="韩剧", target="电视剧/韩剧", match_json='{"origin_country":["KR"]}', sort_order=1, enabled=True),
        CategoryRule(id=2, media_type="tv", name="综艺", target="电视剧/综艺", match_json='{"genre_ids":[10764]}', sort_order=2, enabled=True),
        CategoryRule(id=3, media_type="tv", name="未分类", target="电视剧/未分类", match_json="{}", sort_order=99, enabled=True),
        # 即使人工给未分类写了非空条件，也绝不能当路径先验锁死
        CategoryRule(id=4, media_type="tv", name="未分类剧集", target="电视剧/未分类", match_json='{"genre_ids":[99999]}', sort_order=100, enabled=True),
    ]
    # 位于 /媒体库/电视剧/未分类/某韩剧 时，路径先验必须返回 None，交由 TMDB 规则重新归类！
    segs_uncat = classify.path_segments("/媒体库", "电视剧/未分类/某韩剧 (2026)")
    assert classify.match_rule_by_path(rules, segs_uncat) is None

    # 位于真实明确分类目录 /媒体库/电视剧/综艺/某综艺 时，路径先验仍正常命中「综艺」
    segs_variety = classify.path_segments("/媒体库", "电视剧/综艺/某综艺 (2026)")
    hit = classify.match_rule_by_path(rules, segs_variety)
    assert hit is not None and hit.name == "综艺"


# ---------------------------------------------------------------- D-44: purge-expired 返回 skipped_accounts


def test_d44_purge_expired_reports_skipped_115_account(db_session):
    acc_115 = DriveAccount(
        name="115主号",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        enabled=True,
        runtime_status="active",
    )
    acc_ali = DriveAccount(
        name="阿里备份",
        drive_type="aliyun",
        cookie="refresh_token=rt",
        enabled=True,
        runtime_status="active",
    )
    db_session.add_all([acc_115, acc_ali])
    db_session.commit()

    res = drive_trash.purge_expired_soft_delete_items(db_session, account_id=acc_115.id, trigger="manual")
    assert res["ok"] is True
    assert res["purged"] == 0
    assert len(res["skipped_accounts"]) == 1
    assert res["skipped_accounts"][0]["account"] == "115主号"
    assert res["skipped_accounts"][0]["reason"] == "recycle_auto_clean_disabled"
    assert "115" in res["message"] and "定时自动清空回收站" in res["message"]

    res_ali = drive_trash.purge_expired_soft_delete_items(db_session, account_id=acc_ali.id, trigger="manual")
    assert res_ali["ok"] is True
    assert len(res_ali["skipped_accounts"]) == 1
    assert res_ali["skipped_accounts"][0]["reason"] == "supports_recycle=false"
    assert "App" in res_ali["message"]


def test_overview_includes_dl2_p50_ms(db_session):
    from app.api.routes.overview import _build_overview_payload
    from app.services.dl2_redirect import dl2_stats

    dl2_stats.record_success(drive="115", cache_hit=False, elapsed_ms=35.0)
    payload = _build_overview_payload(db_session, hours=24)
    assert "dl2" in payload
    assert payload["dl2"]["p50_ms"] is not None
    assert payload["dl2"]["sample_count"] >= 1


# ---------------------------------------------------------------- 库内重整异步后台任务 / 进度 / 熔断 / 目录缓存


def test_task_heartbeat_string_fraction_and_dedup_outer_long_task(db_session):
    from app.services import operation_logs, task_heartbeat

    with task_heartbeat.start_task(
        "long_task:library_repair:apply:test_outer",
        kind="long_task",
        module="library_repair",
        action="apply",
        name="库内重整应用",
        stage="apply",
        progress="正在执行",
    ):
        with task_heartbeat.start_task(
            "library_repair:apply:/媒体库",
            kind="library_repair",
            module="library_repair",
            action="apply",
            name="库内重整执行（/媒体库）",
            stage="apply",
        ) as inner_hb:
            inner_hb.beat("apply", progress="15/120")
            running = operation_logs.list_running_operations(db_session)
            matched = [it for it in running["items"] if it["module"] == "library_repair" and it["action"] == "apply"]
            # 外层空进度 @long_task 必须被去重，只留下带真实 15/120 的内层心跳
            assert len(matched) == 1
            assert matched[0]["progress"]["done"] == 15
            assert matched[0]["progress"]["total"] == 120


def test_library_repair_apply_circuit_breaker_and_dir_cache(db_session, monkeypatch):
    from app.services.library_repair import service as lr_service

    # 1. 同目标目录查重缓存：5 个文件移入同一目录只调 1 次 list_dir_names
    list_calls = {"count": 0}

    class _OkAdapter:
        DRIVE_TYPE = "cloud189"
        supports_move = True

        def mkdir(self, _p):
            return {"code": 0, "data": {"fid": "dst_dir_fid"}}

        def rename(self, _fid, _name):
            return {"code": 0}

        def move_files(self, _fids, _to):
            return {"code": 0}

    monkeypatch.setattr(lr_service.applier, "ensure_dir_path", lambda *a, **kw: "dst_dir_fid")

    def _counting_list_dir_names(*a, **kw):
        list_calls["count"] += 1
        return set()

    monkeypatch.setattr(lr_service.applier, "list_dir_names", _counting_list_dir_names)

    ok_items = [
        {
            "action": "move",
            "src_fid": f"fid_{i}",
            "src_path": f"/媒体库/源/ep{i}.mkv",
            "dst_path": f"/媒体库/目标/ep{i}.mkv",
        }
        for i in range(5)
    ]
    res_ok = lr_service.apply_library_repair(
        db_session,
        items=ok_items,
        root="/媒体库",
        refresh_strm=False,
        adapter_override=_OkAdapter(),
    )
    assert res_ok["ok"] is True
    assert res_ok["moved"] == 5
    assert list_calls["count"] == 1

    # 2. 连续失败熔断：8 个持续失败项 + limit=3 -> 第 3 次失败后立即熔断停止
    class _FailAdapter(_OkAdapter):
        def move_files(self, _fids, _to):
            return {"code": 1, "message": "upstream error"}

    fail_items = [
        {
            "action": "move",
            "src_fid": f"bad_{i}",
            "src_path": f"/媒体库/源/bad{i}.mkv",
            "dst_path": f"/媒体库/目标/bad{i}.mkv",
        }
        for i in range(8)
    ]
    res_cb = lr_service.apply_library_repair(
        db_session,
        items=fail_items,
        root="/媒体库",
        refresh_strm=False,
        adapter_override=_FailAdapter(),
        max_consecutive_failures=3,
    )
    assert res_cb["ok"] is False
    assert res_cb["circuit_broken"] is True
    assert res_cb["failed"] == 3


def test_library_repair_apply_cancel_event_stops_gracefully(db_session, monkeypatch):
    import threading
    from app.services.library_repair import service as lr_service

    cancel_ev = threading.Event()
    moved_seen = []

    class _SlowAdapter:
        DRIVE_TYPE = "cloud189"
        supports_move = True

        def move_files(self, fids, _to):
            moved_seen.append(fids[0])
            if len(moved_seen) >= 2:
                cancel_ev.set()
            return {"code": 0}

    monkeypatch.setattr(lr_service.applier, "ensure_dir_path", lambda *a, **kw: "dst_dir_fid")
    monkeypatch.setattr(lr_service.applier, "list_dir_names", lambda *a, **kw: set())

    items = [
        {
            "action": "move",
            "src_fid": f"f_{i}",
            "src_path": f"/媒体库/源/e{i}.mkv",
            "dst_path": f"/媒体库/目标/e{i}.mkv",
        }
        for i in range(6)
    ]
    res = lr_service.apply_library_repair(
        db_session,
        items=items,
        root="/媒体库",
        refresh_strm=False,
        adapter_override=_SlowAdapter(),
        cancel_event=cancel_ev,
    )
    assert res["cancelled"] is True
    assert res["moved"] == 2
    assert res["batch_id"] > 0


# ---------------------------------------------------------------- D-45: 跨盘 native 同步 DetachedInstanceError 回归


def test_d45_native_sync_189_to_115_no_detached_instance_and_monotonic_progress(db_session, monkeypatch):
    from contextlib import contextmanager
    from app.extensions.runtime import sync_executor_dl302 as sync_mod

    acc_189 = DriveAccount(
        name="电信主号",
        drive_type="cloud189",
        cookie="refresh_token=rt189",
        config_json=json.dumps({"refresh_token": "rt189", "lsdir_cache_path": "/媒体库"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
    )
    acc_115 = DriveAccount(
        name="115主号",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "lsdir_cache_path": "/测试"}, ensure_ascii=False),
        enabled=True,
        runtime_status="active",
    )
    db_session.add_all([acc_189, acc_115])
    db_session.commit()

    task = SyncTask(
        uid="sync_test_d45",
        name="189到115",
        enabled=True,
        source_type="netdisk",
        source_path="/媒体库/电视剧/冬季 (2026)",
        source_account_id=acc_189.id,
        target_type="netdisk",
        target_path="/测试/跨盘测试",
        target_account_id=acc_115.id,
        mode="one_way",
        strategy_json="{}",
    )
    db_session.add(task)
    db_session.commit()

    # 精确复现生产触发条件：离开 SessionLocal() 时 expunge_all + resolve_write_adapter 内部 commit
    @contextmanager
    def _fake_session_local():
        try:
            yield db_session
        finally:
            db_session.expire_all()
            db_session.expunge_all()

    monkeypatch.setattr(sync_mod, "SessionLocal", _fake_session_local)
    monkeypatch.setattr(sync_mod, "send_sync_execution_notification", lambda *a, **kw: None)

    class _DummyAdapter:
        def mkdir(self, _p):
            return {"code": 0, "data": {"fid": "dir_115"}}

        def ls_dir(self, _fid="0", **kw):
            return {"code": 0, "data": {"list": []}}

    def _fake_resolve(db, name):
        db.commit()  # 复现 resolve_write_adapter 内部 commit 导致 ORM 属性过期
        return _DummyAdapter(), name

    monkeypatch.setattr("app.services.account_resolver.resolve_write_adapter", _fake_resolve)
    monkeypatch.setattr(
        library_migrate,
        "_collect",
        lambda _ad, _root: (
            [
                {"rel": "Season 01/冬季.S01E01.mkv", "size": 1000, "fid": "f1"},
                {"rel": "Season 01/冬季.S01E02.mkv", "size": 2000, "fid": "f2"},
            ],
            3000,
        ),
    )
    monkeypatch.setattr(library_migrate, "_list_entries", lambda _ad, _dir: [])

    opened_urls: list[str] = []

    class _FakeResp:
        status_code = 200
        headers = {"Content-Length": "1000"}

        def iter_content(self, chunk_size=1024):
            yield b"x" * 1000

        def close(self):
            return None

    def _fake_requests_get(url, **kw):
        opened_urls.append(url)
        return _FakeResp()

    monkeypatch.setattr(library_migrate.requests, "get", _fake_requests_get)

    observed_done_bytes: list[int] = []

    def _fake_115_upload(_ad, *, file_size, progress_cb=None, stream=None, stream_reopener=None, **kw):
        # D-47: 验证延迟打开源流（stream=None），触发 stream_reopener 时同样验证 D-45 无 DetachedInstanceError
        assert stream is None
        if callable(stream_reopener):
            list(stream_reopener())
        if callable(progress_cb):
            progress_cb(file_size // 2, file_size)
            progress_cb(file_size, file_size)
        return {"ok": True, "rapid": False, "file_id": "new_fid"}

    monkeypatch.setattr(cloud115_upload, "upload_stream", _fake_115_upload)

    executor = Dl302SyncExecutor(db_session)
    monkeypatch.setattr(executor, "_read_with_session", lambda loader: loader(db_session))
    monkeypatch.setattr(executor, "_write_with_session", lambda writer: (writer(db_session), db_session.commit())[0])
    monkeypatch.setattr(executor, "_refresh_netdisk_endpoints_if_needed", lambda **kw: None)
    monkeypatch.setattr(executor, "_trigger_post_sync_lsdir_refresh", lambda **kw: None)
    monkeypatch.setattr(executor, "_sync_file_rows", lambda *a, **kw: None)

    orig_emit = executor._emit_progress

    def _spy_emit(log, stats, event=None):
        observed_done_bytes.append(int(stats.get("done_bytes", 0) or 0))
        return orig_emit(log, stats, event=event)

    monkeypatch.setattr(executor, "_emit_progress", _spy_emit)

    exe = executor.run_sync_task(task)
    assert exe.status == "success"
    final_stats = json.loads(exe.stats_json or "{}")
    assert final_stats["copied_files"] == 2
    assert final_stats["failed_files"] == 0
    assert final_stats["done_bytes"] == 3000
    assert len(final_stats.get("recent_events") or []) >= 4
    # 验证 done_bytes 严格单调不减
    assert observed_done_bytes == sorted(observed_done_bytes)
    assert len(opened_urls) == 2


def test_d45_open_source_stream_translates_detached_instance(monkeypatch):
    from sqlalchemy.orm.exc import DetachedInstanceError

    def _raise_detached(*_a, **_kw):
        raise DetachedInstanceError("detached")

    monkeypatch.setattr(library_migrate, "_build_source_dl_urls", _raise_detached)
    with pytest.raises(ApiError) as exc:
        library_migrate._open_source_stream(object(), object(), full_path="/媒体库/a.mkv", fid="f1")
    assert exc.value.code == "NATIVE_SOURCE_ROW_DETACHED"


# ---------------------------------------------------------------- v2.37.1: 全仓限流防封号与有界线程池加固


def test_v2371_global_adapter_throttle_shared_across_instances(monkeypatch):
    from app.extensions.adapters.base_adapter import reset_global_rate_limit_slots
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
    from app.extensions.adapters.quark_adapter import QuarkAdapter

    reset_global_rate_limit_slots()
    q1 = QuarkAdapter(cookie="shared_quark_cookie_abc", no_login=True)
    q2 = QuarkAdapter(cookie="shared_quark_cookie_abc", no_login=True)
    c189 = Cloud189Adapter(cookie="cookie_189_xyz", no_login=True)

    # 默认间隔已从过激的 0.05-0.10s 提升至安全区间
    assert q1._rate_limit_min_interval >= 0.20
    assert c189._rate_limit_min_interval >= 0.15
    # 同驱动+同账号指纹的两个独立实例必须共享同一全局锁与时间戳槽位
    assert q1._rate_limit_lock is q2._rate_limit_lock
    assert q1._global_last_request_box is q2._global_last_request_box

    slept: list[float] = []
    monkeypatch.setattr("app.extensions.adapters.base_adapter.time.sleep", lambda s: slept.append(float(s)))
    q1._throttle_request()
    q2._throttle_request()
    assert slept and slept[0] > 0.0
    reset_global_rate_limit_slots()


def test_v2371_authenticated_site_hourly_quota_and_429_abort(monkeypatch):
    from app.services import resource_search_providers as rsp

    rsp.reset_authenticated_site_rate_state()
    monkeypatch.setenv("RESOURCE_SEARCH_JUYING_HOURLY_LIMIT", "2")
    calls = []

    class _FakeResp:
        def __init__(self, status_code=200, text="{}"):
            self.status_code = status_code
            self.text = text
            self.headers = {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return json.loads(self.text)

    def _fake_get(url, **_kw):
        calls.append(url)
        if "/api/read/v1/movies/" in url:
            return _FakeResp(200, json.dumps({"results": [{"id": 1, "title": "A"}, {"id": 2, "title": "B"}]}))
        return _FakeResp(200, json.dumps({"resources": []}))

    monkeypatch.setattr(rsp.requests, "get", _fake_get)
    prov = rsp.JuyingProvider()
    # 1次列表 + 1次详情已用满 2 次小时配额，第 2 部详情应被配额拦截
    res1 = prov.search("三体", 0, config={"server": "https://www.jying.top", "token": "my_api_key"})
    assert res1.error is None
    assert len(calls) == 2

    # 再搜一次直接返回 RateLimited 且不再发网络请求
    res2 = prov.search("三体2", 0, config={"server": "https://www.jying.top", "token": "my_api_key"})
    assert res2.error_class == "RateLimited"
    assert len(calls) == 2

    # RE0 详情页遇 429 应立即中止剩余详情抓包
    rsp.reset_authenticated_site_rate_state()
    re0_calls = []

    def _fake_re0_get(url, **_kw):
        re0_calls.append(url)
        if "/search" in url:
            return _FakeResp(200, '<a href="/movie/m111111">A</a><a href="/movie/m222222">B</a>')
        return _FakeResp(429, "Too Many Requests")

    monkeypatch.setattr(rsp.requests, "get", _fake_re0_get)
    re0_res = rsp.Re0Provider().search("三体", 0, config={"server": "https://re0.me", "token": "session=abc; cf_clearance=xyz"})
    assert re0_res.error is None
    assert len(re0_calls) == 2  # 1 search + 1 detail(429 -> break)
    rsp.reset_authenticated_site_rate_state()


def test_v2371_telegram_queue_and_share_preview_and_dl2_prewarm(monkeypatch):
    from app.services import dl2_redirect, share_preview_batch, telegram_capture
    from app.services.monitor_organize import runner as mo_runner

    # 1) TG 捕获转存单通道有界队列 + 同任务去重
    assert telegram_capture._TG_SHARE_EXECUTOR._max_workers == 1
    with telegram_capture._TG_QUEUE_LOCK:
        telegram_capture._TG_PENDING_TASK_IDS.add(999001)
    try:
        assert telegram_capture._run_share_task_async(999001) is False
    finally:
        with telegram_capture._TG_QUEUE_LOCK:
            telegram_capture._TG_PENDING_TASK_IDS.discard(999001)

    # 2) 分享批量预览分盘并发上限（115 强制串行 1，其余上限 2）
    assert share_preview_batch._resolve_preview_workers("115", 6, 10) == 1
    assert share_preview_batch._resolve_preview_workers("quark", 6, 10) == 2
    assert share_preview_batch._resolve_preview_workers("cloud189", 6, 10) == 2

    # 3) dl2 预热默认跳过 115（ua_bound=True），保留 189；且在途单飞锁防重叠触发
    urls = [
        "http://127.0.0.1:5116/dl2/115/Movies/A.mkv",
        "http://127.0.0.1:5116/dl2/189/Movies/B.mkv",
    ]
    targets_default = dl2_redirect.extract_dl2_prewarm_targets(urls)
    assert targets_default == [("189", "Movies/B.mkv")]
    targets_with_ua = dl2_redirect.extract_dl2_prewarm_targets(urls, include_ua_bound=True)
    assert len(targets_with_ua) == 2

    monkeypatch.setattr(dl2_redirect, "_PREWARM_INFLIGHT", True)
    assert dl2_redirect.prewarm_dl2_urls_async(urls, force_in_testing=True) == 0

    # 4) 监控整理使用有界线程池 + _call_with_retry 429 退避
    assert mo_runner._ORGANIZE_EXECUTOR._max_workers == 2
    monkeypatch.delenv("XXM_TESTING", raising=False)
    retry_sleeps: list[float] = []
    monkeypatch.setattr("app.services.monitor_organize.applier.time.sleep", lambda s: retry_sleeps.append(float(s)))
    attempts = {"n": 0}

    def _flaky_429():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return "ok"

    assert applier._call_with_retry(_flaky_429, retries=2) == "ok"
    assert retry_sleeps == [1.5]


# ---------------------------------------------------------------- v2.37.2: D-46 / D-47 / D-48 / D-49


def test_d46_cloud115_init_upload_uses_10digit_seconds_and_refreshes_stale_userkey(monkeypatch):
    from urllib.parse import parse_qs

    adapter = Cloud115Adapter(cookie="UID=100;CID=200;SEID=300", no_login=True)
    # 预先放入过期的 userkey 缓存
    adapter._upload_info_cache = {"user_id": "100", "userkey": "stale_old_key", "size_limit": 0}
    refresh_calls = {"n": 0}
    captured_forms: list[dict[str, str]] = []
    captured_k_ec: list[str] = []

    def _fake_uploadinfo_post(url, headers=None, params=None, data=None, timeout=15):
        if "uploadinfo" in url:
            refresh_calls["n"] += 1
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = {"user_id": "100", "userkey": "fresh_valid_key_123456", "size_limit": 0}
            return r
        # initupload.php
        captured_k_ec.append(str((params or {}).get("k_ec") or ""))
        r = MagicMock()
        r.status_code = 200
        if len(captured_k_ec) == 1:
            r.content = json.dumps({"statuscode": 400, "statusmsg": "token invalid"}).encode("utf-8")
        else:
            r.content = json.dumps({"status": 1, "statuscode": 0, "bucket": "b1", "object": "o1"}).encode("utf-8")
        return r

    orig_encrypt = cloud115_upload.Ecdh115Cipher.encrypt

    def _spy_encrypt(self, plain: bytes) -> bytes:
        parsed = {k: v[0] for k, v in parse_qs(plain.decode("utf-8")).items()}
        captured_forms.append(parsed)
        return orig_encrypt(self, plain)

    monkeypatch.setattr(cloud115_upload.requests, "post", _fake_uploadinfo_post)
    monkeypatch.setattr(cloud115_upload.Ecdh115Cipher, "encrypt", _spy_encrypt)

    sha1_lower = hashlib.sha1(b"d46-sample").hexdigest().lower()
    res = cloud115_upload.init_upload(
        adapter,
        parent_folder_id="12345",
        file_name="movie.mkv",
        file_size=1024,
        file_sha1=sha1_lower,
    )
    assert res["status"] == 1
    assert refresh_calls["n"] == 1
    assert len(captured_forms) == 2
    # 关键验证 1：t 必须是 10 位秒级时间戳（不溢出 uint32），fileid 保持大写
    for f in captured_forms:
        assert len(f["t"]) == 10 and f["t"].isdigit()
        assert int(f["t"]) < 0xFFFFFFFF
        assert f["fileid"] == sha1_lower.upper()
    # 关键验证 2：刷新 userkey 后 sig 重新计算并发生变化
    assert captured_forms[0]["sig"] != captured_forms[1]["sig"]


def test_d47_cloud115_upload_stream_preflight_before_downloading_large_file(monkeypatch):
    adapter = Cloud115Adapter(cookie="UID=100;CID=200;SEID=300", no_login=True)
    stream_opened = {"n": 0}

    def _never_open():
        stream_opened["n"] += 1
        yield b"should_not_be_read"

    # 1) 大文件无预知 SHA1 且超出 size_limit：必须在打开源流前直接失败（0 字节下载）
    monkeypatch.setattr(
        cloud115_upload,
        "get_upload_info",
        lambda *_a, **_kw: {"user_id": "100", "userkey": "uk", "size_limit": 1024 * 1024 * 1024},
    )
    with pytest.raises(cloud115_upload.Cloud115UploadError, match="上限"):
        cloud115_upload.upload_stream(
            adapter,
            parent_folder_id="0",
            file_name="huge.mkv",
            file_size=2 * 1024 * 1024 * 1024,
            stream=None,
            stream_reopener=_never_open,
        )
    assert stream_opened["n"] == 0

    # 2) 已知 SHA1 命中秒传：直接先 init_upload，全程不打开源流（0 字节下载）
    monkeypatch.setattr(
        cloud115_upload,
        "init_upload",
        lambda *_a, **_kw: {"status": 2, "fileid": "fid_rapid", "pickcode": "pc_rapid"},
    )
    out = cloud115_upload.upload_stream(
        adapter,
        parent_folder_id="0",
        file_name="cached.mkv",
        file_size=1600 * 1024 * 1024,
        stream=None,
        file_sha1="A" * 40,
        stream_reopener=_never_open,
    )
    assert out["rapid"] is True
    assert stream_opened["n"] == 0


def test_d48_library_repair_apply_rejects_out_of_root_with_400(db_session):
    from app.services.library_repair import apply_library_repair, submit_library_repair_apply_job

    bad_items = [
        {
            "action": "move",
            "src_fid": "f1",
            "src_path": "/测试/越界文件.mkv",
            "dst_path": "/媒体库/电影/越界文件.mkv",
        }
    ]
    # 同步 apply 必须直接抛 400 LIBRARY_REPAIR_PATH_OUT_OF_ROOT，不落入 failed=1
    with pytest.raises(ApiError) as exc1:
        apply_library_repair(db_session, root="/媒体库", items=bad_items, dry_run=False)
    assert exc1.value.http_status == 400
    assert exc1.value.code == "LIBRARY_REPAIR_PATH_OUT_OF_ROOT"

    # 异步 submit 也必须同步拦截返 400，不创建后台任务
    with pytest.raises(ApiError) as exc2:
        submit_library_repair_apply_job(db_session, root="/媒体库", items=bad_items, dry_run=False)
    assert exc2.value.http_status == 400
    assert exc2.value.code == "LIBRARY_REPAIR_PATH_OUT_OF_ROOT"


def test_drama_auto_delete_on_complete_toggle_safety_and_deletion(db_session, monkeypatch):
    from datetime import datetime, timezone
    from app.models.operation_log import OperationLog
    from app.models.sync_task_drama_link import SyncTaskDramaLink
    from app.models.task import Task
    from app.models.task_savepath_snapshot import TaskSavepathSnapshot
    from app.services import drama_update_progress as dup

    tmdb_stub = {"status": "Returning Series", "last_episode_to_air": {"season_number": 1, "episode_number": 12, "air_date": "2026-01-01"}}
    monkeypatch.setattr(
        "app.services.tmdb_cache.get_tmdb_detail_cached",
        lambda _db, *, media_type, tmdb_id: (True, dict(tmdb_stub), [], [], None),
    )

    def _mk_task(uid: str, *, auto_del: bool, media_type: str = "tv", tmdb_id: int = 1001, saved_ep: int = 12):
        t = Task(
            task_uid=uid,
            task_type="drama",
            taskname=f"剧集-{uid}",
            shareurl="https://pan.quark.cn/s/demo",
            savepath=f"/媒体库/{uid}",
            tmdb_id=tmdb_id,
            tmdb_media_type=media_type,
            enabled=True,
            extra_json=json.dumps({"auto_delete_on_complete": auto_del}, ensure_ascii=False),
        )
        db_session.add(t)
        db_session.flush()
        db_session.add(SyncTaskDramaLink(sync_task_uid="sync_u1", task_uid=uid, sort_order=0))
        if media_type == "tv":
            snap = TaskSavepathSnapshot(
                task_uid=uid,
                savepath=f"/媒体库/{uid}",
                files_json="[]",
                file_count=saved_ep,
                saved_latest_season=1,
                saved_latest_episode=saved_ep,
                captured_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
            db_session.add(snap)
        db_session.commit()
        return t

    # 1) 开关关闭：即使已完结且追平也绝不删除
    tmdb_stub["status"] = "Ended"
    t_off = _mk_task("uid_off", auto_del=False, saved_ep=12)
    ok_off, _ = dup.maybe_auto_delete_completed_drama_task(db_session, t_off.id, execution=SimpleNamespace(status="success"))
    assert ok_off is False
    assert db_session.get(Task, t_off.id) is not None

    # 2) 开关开启但连载中（Returning Series）：绝不删除
    tmdb_stub["status"] = "Returning Series"
    t_airing = _mk_task("uid_airing", auto_del=True, saved_ep=12)
    ok_air, _ = dup.maybe_auto_delete_completed_drama_task(db_session, t_airing.id, execution=SimpleNamespace(status="success"))
    assert ok_air is False
    assert db_session.get(Task, t_airing.id) is not None

    # 3) 开关开启 + 已完结但仍落后（saved=8 / latest=12）：绝不删除
    tmdb_stub["status"] = "Ended"
    t_behind = _mk_task("uid_behind", auto_del=True, saved_ep=8)
    ok_beh, _ = dup.maybe_auto_delete_completed_drama_task(db_session, t_behind.id, execution=SimpleNamespace(status="success"))
    assert ok_beh is False
    assert db_session.get(Task, t_behind.id) is not None

    # 4) 开关开启 + 已完结且追至最新 + 执行失败/partial：绝不删除
    t_fail = _mk_task("uid_fail", auto_del=True, saved_ep=12)
    ok_fail, _ = dup.maybe_auto_delete_completed_drama_task(db_session, t_fail.id, execution=SimpleNamespace(status="partial"))
    assert ok_fail is False
    assert db_session.get(Task, t_fail.id) is not None

    # 5) 开关开启 + 已完结且追至最新 + success：自动删除任务、清理关联链接并写操作日志
    t_done = _mk_task("uid_done", auto_del=True, saved_ep=12)
    tid_done = t_done.id
    ok_done, reason_done = dup.maybe_auto_delete_completed_drama_task(
        db_session, tid_done, execution=SimpleNamespace(status="success"), trigger="scheduler"
    )
    db_session.commit()
    assert ok_done is True
    assert "S01E12" in reason_done
    assert db_session.get(Task, tid_done) is None
    assert db_session.query(SyncTaskDramaLink).filter(SyncTaskDramaLink.task_uid == "uid_done").count() == 0
    oplog = (
        db_session.query(OperationLog)
        .filter(OperationLog.module == "drama", OperationLog.action == "auto_delete_completed", OperationLog.target_id == str(tid_done))
        .first()
    )
    assert oplog is not None

    # 6) 电影任务 + 开关开启 + 本次转存成功：自动删除
    t_movie = _mk_task("uid_movie", auto_del=True, media_type="movie", tmdb_id=2002)
    tid_movie = t_movie.id
    ok_mv, _ = dup.maybe_auto_delete_completed_drama_task(
        db_session, tid_movie, execution=SimpleNamespace(status="success", _has_new_files=True), trigger="manual_stream"
    )
    db_session.commit()
    assert ok_mv is True
    assert db_session.get(Task, tid_movie) is None


def test_d46_sorted_form_encoding_and_status7_and_stream_truncation(monkeypatch):
    adapter = Cloud115Adapter(cookie="UID=100;CID=200;SEID=300", no_login=True)
    adapter._upload_info_cache = {"user_id": "100", "userkey": "uk_test_1234", "size_limit": 0}
    raw_plains: list[str] = []

    orig_encrypt = cloud115_upload.Ecdh115Cipher.encrypt

    def _spy_encrypt(self, plain: bytes) -> bytes:
        raw_plains.append(plain.decode("utf-8"))
        return orig_encrypt(self, plain)

    step = {"n": 0}

    def _fake_post(url, headers=None, params=None, data=None, timeout=20):
        step["n"] += 1
        r = MagicMock()
        r.status_code = 200
        if step["n"] == 1:
            r.content = json.dumps(
                {"status": 7, "statuscode": 701, "sign_key": "sk_abc", "sign_check": "0-15"}
            ).encode("utf-8")
        else:
            r.content = json.dumps({"status": 2, "statuscode": 0, "fileid": "f_ok", "pickcode": "pc_ok"}).encode("utf-8")
        return r

    monkeypatch.setattr(cloud115_upload.Ecdh115Cipher, "encrypt", _spy_encrypt)
    monkeypatch.setattr(cloud115_upload.requests, "post", _fake_post)

    # 1) status=7 完整闭环：无论 STEP 1（无 preid）还是 STEP 2（带 sign_key/sign_val），最后一个键必须是 userid（绝不能是 token 或 sign_val）
    res = cloud115_upload.init_upload(
        adapter,
        parent_folder_id="123",
        file_name="冬季.S01E02.mkv",
        file_size=1024,
        file_sha1="A" * 40,
        pre_sha1="",
        sign_range_reader=lambda s, e: b"0123456789abcdef"[s : e + 1],
    )
    assert res["status"] == 2
    assert len(raw_plains) == 2
    for qs in raw_plains:
        keys = [part.split("=", 1)[0] for part in qs.split("&")]
        assert keys == sorted(keys)
        assert keys[-1] == "userid"

    # 2) status=7 但未提供 sign_range_reader 时必须明确抛错，绝不静默返回
    step["n"] = 0
    with pytest.raises(cloud115_upload.Cloud115UploadError, match="sign_range_reader"):
        cloud115_upload.init_upload(
            adapter,
            parent_folder_id="123",
            file_name="x.mkv",
            file_size=1024,
            file_sha1="A" * 40,
            sign_range_reader=None,
        )

    # 3) upload_stream 上游源流截断（期望 1000 B，实读 10 B）直接中止报错
    with pytest.raises(cloud115_upload.Cloud115UploadError, match="源流不完整"):
        cloud115_upload.upload_stream(
            adapter,
            parent_folder_id="123",
            file_name="trunc.mkv",
            file_size=1000,
            stream=[b"0123456789"],
        )


def test_v2375_stop_completed_includes_movies_and_card_run_stream_auto_deletes(db_session, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.api.routes import tasks as tasks_route
    from app.models.task import Task
    from app.models.tmdb_media_cache import TMDBMediaCache

    lang, plang = tasks_route._tmdb_lang_pair(db_session)
    db_session.add_all(
        [
            TMDBMediaCache(
                media_type="movie",
                tmdb_id=9001,
                language=lang,
                poster_language=plang,
                display_title="电影A",
                status="Released",
                payload_json=json.dumps({"id": 9001, "status": "Released", "title": "电影A"}, ensure_ascii=False),
            ),
            TMDBMediaCache(
                media_type="movie",
                tmdb_id=9002,
                language=lang,
                poster_language=plang,
                display_title="电影B",
                status="Released",
                payload_json=json.dumps({"id": 9002, "status": "Released", "title": "电影B"}, ensure_ascii=False),
            ),
        ]
    )
    t_mv_del = Task(
        task_uid="uid_mv_del",
        task_type="drama",
        taskname="电影A",
        shareurl="https://pan.quark.cn/s/mva",
        savepath="/转存目录",
        enabled=True,
        tmdb_id=9001,
        tmdb_media_type="movie",
        transferred_history_json=json.dumps([{"file_name": "电影A.mkv"}], ensure_ascii=False),
        extra_json=json.dumps({"auto_delete_on_complete": True}, ensure_ascii=False),
    )
    t_mv_stop = Task(
        task_uid="uid_mv_stop",
        task_type="drama",
        taskname="电影B",
        shareurl="https://pan.quark.cn/s/mvb",
        savepath="/转存目录",
        enabled=True,
        tmdb_id=9002,
        tmdb_media_type="movie",
        transferred_history_json=json.dumps([{"file_name": "电影B.mkv"}], ensure_ascii=False),
        extra_json=json.dumps({"auto_delete_on_complete": False}, ensure_ascii=False),
    )
    db_session.add_all([t_mv_del, t_mv_stop])
    db_session.commit()
    id_del, id_stop = t_mv_del.id, t_mv_stop.id

    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"user-agent": "pytest"})
    fake_cur = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))

    # 1) stop-completed 同时覆盖已上映电影（Released）：开自删的删掉，未开的停用
    out = tasks_route.post_stop_completed_drama_tasks(fake_req, current=fake_cur, db=db_session)
    assert out.checked >= 2
    assert out.deleted == 1
    assert out.stopped == 1
    assert db_session.get(Task, id_del) is None
    rem = db_session.get(Task, id_stop)
    assert rem is not None and rem.enabled is False

    # 2) 卡片「▶ 运行」调用的 POST /api/tasks/run/stream 执行成功后触发自动删除，并在 done 事件带 task_deleted=True
    t_card = Task(
        task_uid="uid_mv_card_stream",
        task_type="drama",
        taskname="电影卡片运行测试",
        shareurl="https://pan.quark.cn/s/mvc",
        savepath="/转存目录",
        enabled=True,
        tmdb_id=9001,
        tmdb_media_type="movie",
        transferred_history_json=json.dumps([{"file_name": "电影A.mkv"}], ensure_ascii=False),
        extra_json=json.dumps({"auto_delete_on_complete": True}, ensure_ascii=False),
    )
    db_session.add(t_card)
    db_session.commit()
    id_card = t_card.id

    class _SessionProxy:
        def __enter__(self):
            return db_session

        def __exit__(self, *args):
            return False

        def close(self):
            return None

        def __getattr__(self, name):
            return getattr(db_session, name)

    monkeypatch.setattr(tasks_route, "SessionLocal", lambda: _SessionProxy())
    fake_exe = SimpleNamespace(
        id=999,
        task_id=id_card,
        status="success",
        started_at=datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
        tree_summary=None,
        message="ok",
        stage="完成",
        run_log="ok",
        adapter_snapshot=None,
        plugins_snapshot=None,
        adapter_snapshot_json=None,
        plugins_snapshot_json=None,
        tree_summary_json=None,
        _has_new_files=False,
    )
    monkeypatch.setattr(tasks_route.TaskExecutor, "run_task", lambda self, *a, **kw: fake_exe)

    from app.schemas.task import TaskCreateIn

    payload = TaskCreateIn(
        task_uid="uid_mv_card_stream",
        task_type="drama",
        taskname="电影卡片运行测试",
        shareurl="https://pan.quark.cn/s/mvc",
        savepath="/转存目录",
        tmdb_id=9001,
        tmdb_media_type="movie",
        extra={"auto_delete_on_complete": True},
    )
    resp = tasks_route.post_run_task_stream_by_payload(fake_req, payload=payload, current=fake_cur)
    import asyncio

    async def _drain() -> bytes:
        buf = bytearray()
        async for part in resp.body_iterator:
            buf.extend(part if isinstance(part, (bytes, bytearray)) else str(part).encode("utf-8"))
        return bytes(buf)

    chunks = asyncio.run(_drain()).decode("utf-8")
    assert '"task_deleted": true' in chunks
    assert db_session.get(Task, id_card) is None


def test_d12_option_b_library_health_tiers_ignore_and_selfcheck(db_session, tmp_path, monkeypatch):
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import dl302_strm, library_health
    from app.services.selfcheck.checks import check_data_library_health

    strm_root = tmp_path / "strm"
    sd_dir = strm_root / "电视剧" / "父子刑警 (2014)" / "Season 01"
    var_dir = strm_root / "电视剧" / "综艺" / "后会友期" / "Season 01"
    sd_dir.mkdir(parents=True, exist_ok=True)
    var_dir.mkdir(parents=True, exist_ok=True)
    # 放封面 + 1024x576 SD 老片 mediainfo（1.5 Mbps，介于 SD 剧集阈值 2 Mbps 与半档 1 Mbps 之间 → info，有字幕轨）
    (sd_dir.parent / "poster.jpg").write_bytes(b"jpg")
    (sd_dir / "父子刑警.S01E01-mediainfo.json").write_text(
        json.dumps(
            {
                "format": {"bit_rate": "1500000", "duration": "2700"},
                "streams": [
                    {"codec_type": "video", "width": 1024, "height": 576},
                    {"codec_type": "subtitle"},
                ],
            }
        ),
        encoding="utf-8",
    )

    acc = DriveAccount(name="夸克D12", drive_type="quark", enabled=True, runtime_status="active", cookie="k=v")
    db_session.add(acc)
    db_session.flush()
    db_session.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="quark",
                parent_fid="p1",
                fid="f1",
                full_path="/媒体库/电视剧/父子刑警 (2014)/Season 01/父子刑警.S01E01.mkv",
                name="父子刑警.S01E01.mkv",
                is_dir=False,
                size=506_000_000,
            ),
            # 综艺目录（应被默认 LIBRARY_HEALTH_IGNORE_GLOBS=**/综艺/** 跳过，既不计入命名/无封面也不计入总数）
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="quark",
                parent_fid="p2",
                fid="f2",
                full_path="/媒体库/电视剧/综艺/后会友期/Season 01/bad_variety_clip.avi",
                name="bad_variety_clip.avi",
                is_dir=False,
                size=100_000_000,
            ),
        ]
    )
    db_session.commit()

    monkeypatch.setattr(dl302_strm, "load_effective_strm_config", lambda _db: {"strm_root_dir": str(strm_root)})
    monkeypatch.setenv("LIBRARY_HEALTH_IGNORE_GLOBS", "**/综艺/**")

    # 验收 1 & 3：SD 老片（1.5 Mbps）只归 info、综艺被忽略 → selfcheck 必须 PASS！
    rep1 = library_health.scan_library_health(db_session, root="/媒体库", strm_root_override=str(strm_root))
    assert rep1["total_videos"] == 1
    assert rep1["ignored_count"] == 1
    assert rep1["counts"]["low_bitrate"] == 1
    assert rep1["severe_counts"]["low_bitrate"] == 0
    assert rep1["severe_total"] == 0
    assert rep1["samples"]["low_bitrate"][0]["severity"] == "info"
    assert rep1["samples"]["low_bitrate"][0]["resolution_tier"] == "sd"
    chk1 = check_data_library_health(db_session)
    assert chk1["status"] == "pass"
    assert "需处理 0 项" in chk1["message"]
    assert "severe_counts" in chk1["evidence"] and "counts" in chk1["evidence"]

    # 验收 4：移除 mediainfo → 归 quality_unknown（info），不进 low_bitrate，不触发 WARN
    (sd_dir / "父子刑警.S01E01-mediainfo.json").unlink()
    rep4 = library_health.scan_library_health(db_session, root="/媒体库", strm_root_override=str(strm_root))
    assert rep4["counts"]["low_bitrate"] == 0
    assert rep4["counts"]["quality_unknown"] == 1
    assert rep4["samples"]["quality_unknown"][0]["severity"] == "info"
    assert rep4["severe_total"] == 0
    chk4 = check_data_library_health(db_session)
    assert chk4["status"] == "pass"

    # 验收 2：480p / 0.4 Mbps 糊片（< SD 剧集半档 1.0 Mbps）→ severe，selfcheck 必须仍报 WARN！
    (sd_dir / "父子刑警.S01E01-mediainfo.json").write_text(
        json.dumps(
            {
                "format": {"bit_rate": "400000", "duration": "2700"},
                "streams": [
                    {"codec_type": "video", "width": 854, "height": 480},
                    {"codec_type": "subtitle"},
                ],
            }
        ),
        encoding="utf-8",
    )
    rep2 = library_health.scan_library_health(db_session, root="/媒体库", strm_root_override=str(strm_root))
    assert rep2["counts"]["low_bitrate"] == 1
    assert rep2["severe_counts"]["low_bitrate"] == 1
    assert rep2["samples"]["low_bitrate"][0]["severity"] == "severe"
    chk2 = check_data_library_health(db_session)
    assert chk2["status"] == "warn"
    assert "需处理 1 项" in chk2["message"]

    # 文件级 .healthignore 优先级高于 env：写规则忽略父子刑警后应 0 视频 0 告警
    (strm_root / ".healthignore").write_text("# 忽略测试老片\n**/父子刑警*/**\n", encoding="utf-8")
    rep_ig = library_health.scan_library_health(db_session, root="/媒体库", strm_root_override=str(strm_root))
    assert rep_ig["total_videos"] == 0
    assert rep_ig["ignored_count"] == 2
    assert check_data_library_health(db_session)["status"] == "pass"


def test_v2376_115_recycle_list_restore_and_scheduled_clean(db_session, monkeypatch):
    import time
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.models.drive_account import DriveAccount

    adapter = Cloud115Adapter(cookie="UID=1;CID=2;SEID=3", no_login=True)
    assert adapter.supports_recycle is True
    calls: list[tuple[str, str, dict]] = []

    now_ts = int(time.time())
    old_ts = now_ts - 45 * 86400
    fresh_ts = now_ts - 2 * 86400

    def _fake_req(session, method, url, **kw):
        calls.append((method, url, kw))
        r = MagicMock()
        if url.endswith("/rb"):
            r.json.return_value = {
                "state": True,
                "data": [
                    {"id": "rid_old", "file_name": "old.mkv", "file_size": "1024", "dtime": str(old_ts), "cid": "10", "parent_name": "电影"},
                    {"id": "rid_fresh", "file_name": "fresh.mkv", "file_size": "2048", "dtime": str(fresh_ts), "cid": "10", "parent_name": "电影"},
                ],
            }
        else:
            r.json.return_value = {"state": True}
        return r

    monkeypatch.setattr(adapter, "_request", _fake_req)

    # 1) 回收站列表与还原协议校验
    items = adapter.recycle_list(page=1, size=30)
    assert [it["record_id"] for it in items] == ["rid_old", "rid_fresh"]
    assert items[0]["dtime"] == old_ts
    res_rev = adapter.recycle_restore(["rid_fresh"])
    assert res_rev["code"] == 0
    assert any(u.endswith("/rb/revert") and kw["data"] == {"rid[0]": "rid_fresh"} for _m, u, kw in calls)

    # 2) 按保留 30 天定时清理：仅删 rid_old，保留 rid_fresh，并按 6 位安全密钥传参
    acc_115 = DriveAccount(
        name="115自动清理",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps(
            {
                "cookie": "UID=1;CID=2;SEID=3",
                "recycle_auto_clean_enabled": True,
                "recycle_keep_days": "30",
                "recycle_password": "123456",
            },
            ensure_ascii=False,
        ),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc_115)
    db_session.commit()

    calls.clear()
    out_30d = drive_trash.purge_expired_soft_delete_items(
        db_session, account_id=acc_115.id, trigger="scheduler", adapter_override=adapter
    )
    assert out_30d["ok"] is True
    assert out_30d["purged"] == 1
    assert out_30d["recycle_cleaned_accounts"] == 1
    clean_calls = [(u, kw["data"]) for _m, u, kw in calls if u.endswith("/rb/secret_del")]
    assert clean_calls == [("https://webapi.115.com/rb/secret_del", {"tid": "rid_old", "password": "123456"})]

    # 3) recycle_keep_days=0 且未填密码：传 tid="" + password="000000" 一键清空全部回收站
    acc_115.config_json = json.dumps(
        {
            "cookie": "UID=1;CID=2;SEID=3",
            "recycle_auto_clean_enabled": True,
            "recycle_keep_days": "0",
            "recycle_password": "",
        },
        ensure_ascii=False,
    )
    db_session.commit()
    calls.clear()
    out_all = drive_trash.purge_expired_soft_delete_items(
        db_session, account_id=acc_115.id, trigger="scheduler", adapter_override=adapter
    )
    assert out_all["ok"] is True
    assert out_all["recycle_cleaned_accounts"] == 1
    clean_calls_all = [(u, kw["data"]) for _m, u, kw in calls if u.endswith("/rb/secret_del")]
    assert clean_calls_all == [("https://webapi.115.com/rb/secret_del", {"tid": "", "password": "000000"})]


def test_v2377_untransferred_movie_not_ended_cloudsaver_timeout_and_short_breaker(db_session, monkeypatch):
    import requests as _req
    from types import SimpleNamespace
    from app.api.routes import tasks as tasks_route
    from app.models.task import Task
    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services import resource_search
    from app.services.resource_search_providers import CloudSaverClient, CloudSaverProvider, _get_cloudsaver_timeout

    # 1) TMDB 已上映（Released）但零链接/未实际转存的电影：subscription_completed=False，且 stop-completed 绝不误停
    lang, plang = tasks_route._tmdb_lang_pair(db_session)
    db_session.add(
        TMDBMediaCache(
            media_type="movie",
            tmdb_id=9501,
            language=lang,
            poster_language=plang,
            display_title="心乡迷踪",
            status="Released",
            payload_json=json.dumps({"id": 9501, "status": "Released", "title": "心乡迷踪"}, ensure_ascii=False),
        )
    )
    t_pending = Task(
        task_uid="uid_xinxiang_pending",
        task_type="drama",
        taskname="心乡迷踪",
        shareurl="",
        savepath="/测试",
        enabled=True,
        tmdb_id=9501,
        tmdb_media_type="movie",
        transferred_history_json=None,
        extra_json=json.dumps({"auto_delete_on_complete": True, "auto_search": True}, ensure_ascii=False),
    )
    db_session.add(t_pending)
    db_session.commit()

    out_dto = tasks_route._task_out(db_session, t_pending, tmdb_status_map={("movie", 9501): "Released"})
    assert out_dto.tmdb_is_ended is True
    assert out_dto.subscription_completed is False

    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"user-agent": "pytest"})
    fake_cur = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))
    stop_res = tasks_route.post_stop_completed_drama_tasks(fake_req, current=fake_cur, db=db_session)
    assert stop_res.matched == 0
    assert stop_res.stopped == 0
    assert stop_res.deleted == 0
    still = db_session.get(Task, t_pending.id)
    assert still is not None and still.enabled is True

    # 2) CloudSaver 默认读超时 25s 且支持 CLOUDSAVER_READ_TIMEOUT_SECONDS 覆盖 + 明确超时提示文案
    monkeypatch.delenv("CLOUDSAVER_READ_TIMEOUT_SECONDS", raising=False)
    assert _get_cloudsaver_timeout() == (3.05, 25.0)
    monkeypatch.setenv("CLOUDSAVER_READ_TIMEOUT_SECONDS", "40")
    assert _get_cloudsaver_timeout() == (3.05, 40.0)
    cs_provider = CloudSaverProvider()
    monkeypatch.setattr(
        CloudSaverClient,
        "auto_login_search",
        lambda self, kw: (_ for _ in ()).throw(_req.exceptions.ReadTimeout("timed out")),
    )
    res_to = cs_provider.search(
        "后会友期",
        0,
        config={"server": "http://127.0.0.1:8018", "username": "u", "password": "p", "token": "t"},
    )
    assert res_to.error_class == "timeout"
    assert res_to.error == "CloudSaver 搜索超过 40s 超时"

    # 3) 自建源（cloudsaver / pansou）熔断窗口为 60s（非 600s）
    assert "cloudsaver" in resource_search._SELF_HOSTED_PROVIDER_KEYS
    assert "pansou" in resource_search._SELF_HOSTED_PROVIDER_KEYS
    assert resource_search._SELF_HOSTED_CIRCUIT_OPEN_SECONDS == 60.0


def test_v2378_d39_offline_115_direct_links_and_scheme_isolation(db_session, monkeypatch):
    from types import SimpleNamespace
    import pytest
    from app.api.routes import offline_tasks as offline_route
    from app.core.errors import ApiError
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.models.drive_account import DriveAccount
    from app.services.offline_downloads import (
        list_offline_capable_accounts,
        validate_offline_url,
    )

    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"user-agent": "pytest"})
    fake_cur = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))

    # 1) 无任何支持离线账号时，默认仅收 magnet:?，HTTP 直链返 400 OFFLINE_MAGNET_REQUIRED
    with pytest.raises(ApiError) as ei_no_acc:
        validate_offline_url(db_session, "https://example.com/a.mp4")
    assert ei_no_acc.value.http_status == 400
    assert ei_no_acc.value.code == "OFFLINE_MAGNET_REQUIRED"

    # 2) 新增 115 + 夸克 账号
    acc_115 = DriveAccount(name="115测试", drive_type="115", cookie="", enabled=True, priority=10, config_json="{}")
    acc_quark = DriveAccount(name="夸克测试", drive_type="quark", cookie="", enabled=True, priority=20, config_json="{}")
    db_session.add_all([acc_115, acc_quark])
    db_session.commit()

    capable = list_offline_capable_accounts(db_session)
    assert len(capable) == 1
    assert capable[0]["name"] == "115测试"
    assert set(capable[0]["supported_schemes"]) >= {"magnet", "http", "https", "ed2k", "ftp"}

    # 3) 115 放开 http/https/ed2k/ftp/magnet
    for ok_url in (
        "https://example.com/a.mp4",
        "http://dl.example.org/movie.mkv",
        "ed2k://|file|demo.mkv|123456|0123456789ABCDEF0123456789ABCDEF|/",
        "ftp://files.example.org/demo.iso",
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
    ):
        res = offline_route.post_offline_task(
            fake_req,
            offline_route.OfflineTaskCreateIn(
                taskname="d39-test",
                shareurl=ok_url,
                savepath="/测试/_retest",
                account_name="115测试",
                auto_submit=False,
            ),
            current=fake_cur,
            db=db_session,
        )
        assert res["ok"] is True and int(res["task_id"]) > 0

    # 4) 115 拦截非法协议、空主机、.local、回环及私有内网网段 -> 400 OFFLINE_URL_INVALID
    for bad_url in (
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://127.0.0.1/secret.mp4",
        "https://localhost/a.mp4",
        "https://nas.local/a.mp4",
        "http://192.168.1.10/a.mp4",
        "http://10.0.0.5/a.mp4",
        "http://172.16.0.8/a.mp4",
        "https://example.com/a b.mp4",
    ):
        with pytest.raises(ApiError) as ei_bad:
            validate_offline_url(db_session, bad_url, account_name="115测试")
        assert ei_bad.value.http_status == 400
        assert ei_bad.value.code == "OFFLINE_URL_INVALID"

    # 5) 不支持离线的网盘（如夸克）返 400 OFFLINE_UNSUPPORTED
    with pytest.raises(ApiError) as ei_unsup:
        validate_offline_url(db_session, "https://example.com/a.mp4", account_name="夸克测试")
    assert ei_unsup.value.http_status == 400
    assert ei_unsup.value.code == "OFFLINE_UNSUPPORTED"

    # 6) 115 query_offline 兼容 info_hash 与 url 回退匹配
    adapter = Cloud115Adapter(cookie="UID=1_A_1; CID=2; SEID=3", no_login=True)
    monkeypatch.setattr(
        adapter,
        "list_offline",
        lambda: [
            {
                "task_id": "abc123",
                "url": "https://example.com/a.mp4",
                "name": "a.mp4",
                "state": "done",
                "percent": 100.0,
                "size": 1024,
                "file_id": "999",
            }
        ],
    )
    q1 = adapter.query_offline("https://example.com/a.mp4")
    assert q1["state"] == "done" and q1["percent"] == 100.0


def test_v23710_cloud189_recycle_list_clean_and_scheduled_purge(db_session, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
    from app.models.drive_account import DriveAccount
    from app.services import drive_trash

    adapter = Cloud189Adapter(cookie="", no_login=True)
    monkeypatch.setattr(adapter, "_ensure_login", lambda: None)

    now_cst = datetime.now(timezone(timedelta(hours=8)))
    old_str = (now_cst - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
    new_str = (now_cst - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")

    def fake_request(method, url, **kwargs):
        assert "listRecycleBinFiles.action" in url
        return SimpleNamespace(
            status_code=200,
            text="{}",
            raise_for_status=lambda: None,
            json=lambda: {
                "res_code": 0,
                "res_message": "成功",
                "count": 2,
                "folderList": [
                    {"id": 1001, "name": "old_folder", "lastOpTime": old_str, "pathStr": "个人文件/媒体库"},
                ],
                "fileList": [
                    {"id": 2002, "name": "new_movie.mkv", "size": 1024, "lastOpTime": new_str, "pathStr": "个人文件/媒体库"},
                ],
            },
        )

    batch_calls: list[tuple[str, list[dict]]] = []

    def fake_create(task_type, task_infos, target_folder_id=""):
        batch_calls.append((task_type, list(task_infos)))
        return "tid-189-1"

    def fake_check(task_type, task_id):
        return {"res_code": 0, "taskStatus": 4, "successedCount": len(batch_calls[-1][1])}

    monkeypatch.setattr(adapter, "_request", fake_request)
    monkeypatch.setattr(adapter, "_open_batch_create_task", fake_create)
    monkeypatch.setattr(adapter, "_open_batch_check_task", fake_check)

    # 1) recycle_list 同时解析 folderList 与 fileList
    rows = adapter.recycle_list(page=1, size=50)
    assert len(rows) == 2
    assert {r["record_id"]: r["is_dir"] for r in rows} == {"1001": True, "2002": False}

    # 2) 默认关闭时不清理天翼原生回收站，并写入 skipped_accounts
    acc_189 = DriveAccount(
        name="天翼测试",
        drive_type="cloud189",
        cookie="",
        config_json=json.dumps({"recycle_auto_clean_enabled": False, "recycle_keep_days": "30"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc_189)
    db_session.commit()

    res_off = drive_trash.purge_expired_soft_delete_items(
        db_session, account_id=acc_189.id, trigger="scheduler", adapter_override=adapter
    )
    assert res_off["ok"] is True and res_off["purged"] == 0
    assert batch_calls == []
    assert res_off["skipped_accounts"][0]["reason"] == "recycle_auto_clean_disabled"

    # 3) 开启 keep_days=30：仅清理超过 30 天的 old_folder (1001)，保留 2 天前的 new_movie.mkv (2002)
    acc_189.config_json = json.dumps({"recycle_auto_clean_enabled": True, "recycle_keep_days": "30"})
    db_session.commit()
    res_30 = drive_trash.purge_expired_soft_delete_items(
        db_session, account_id=acc_189.id, trigger="scheduler", adapter_override=adapter
    )
    assert res_30["ok"] is True and res_30["purged"] == 1 and res_30["recycle_cleaned_accounts"] == 1
    assert batch_calls == [("CLEAR_RECYCLE", [{"fileId": "1001", "fileName": "old_folder", "isFolder": 1}])]

    # 4) 开启 keep_days=0：全量清空天翼原生回收站（2 项全部 CLEAR_RECYCLE）
    batch_calls.clear()
    acc_189.config_json = json.dumps({"recycle_auto_clean_enabled": True, "recycle_keep_days": "0"})
    db_session.commit()
    res_all = drive_trash.purge_expired_soft_delete_items(
        db_session, account_id=acc_189.id, trigger="scheduler", adapter_override=adapter
    )
    assert res_all["ok"] is True and res_all["purged"] == 2 and res_all["recycle_cleaned_accounts"] == 1
    assert len(batch_calls) == 1 and batch_calls[0][0] == "CLEAR_RECYCLE"
    assert {x["fileId"] for x in batch_calls[0][1]} == {"1001", "2002"}


def test_v23711_juying_personal_key_fanout_and_rate_limits(monkeypatch):
    from types import SimpleNamespace
    from app.services import resource_search_providers as rsp

    rsp.reset_authenticated_site_rate_state()
    monkeypatch.delenv("JUYING_PERSONAL_DETAIL_LIMIT", raising=False)
    monkeypatch.delenv("JUYING_PERSONAL_DEEP_DETAIL_LIMIT", raising=False)

    assert rsp._AUTHENTICATED_SITE_LIMITS["juying"] == (2.5, 4.0, 40)
    assert rsp._juying_personal_detail_limit(0) == 1
    assert rsp._juying_personal_detail_limit(1) == 2

    detail_urls: list[str] = []

    def fake_get(url, **kwargs):
        if "/api/read/v1/movies/" in url:
            return SimpleNamespace(
                status_code=200,
                text="{}",
                raise_for_status=lambda: None,
                json=lambda: {"results": [{"id": 101, "title": "A"}, {"id": 102, "title": "B"}, {"id": 103, "title": "C"}]},
            )
        detail_urls.append(url)
        return SimpleNamespace(
            status_code=200,
            text="{}",
            raise_for_status=lambda: None,
            json=lambda: {"resources": [{"share_link": f"https://115cdn.com/s/sw{len(detail_urls)}", "title": "115资源"}]},
        )

    monkeypatch.setattr(rsp.requests, "get", fake_get)
    prov = rsp.JuyingProvider()
    res_norm = prov.search("沙丘", 0, drive_type="115", config={"server": "https://www.jying.top", "token": "k"})
    assert res_norm.error is None
    assert len(detail_urls) == 1

    detail_urls.clear()
    res_deep = prov.search("沙丘", 1, drive_type="115", config={"server": "https://www.jying.top", "token": "k"})
    assert res_deep.error is None
    assert len(detail_urls) == 2


def test_v23711_health_github_url_and_version_check(db_session, monkeypatch):
    from types import SimpleNamespace
    from app.api.routes import health as health_route
    from app.core.version import APP_VERSION

    health_route.clear_version_check_cache()
    monkeypatch.delenv("APP_GITHUB_REPO", raising=False)
    monkeypatch.delenv("BUILD_TAG", raising=False)

    h = health_route.health(db=db_session)
    assert h["github_repo"] == "hufangchao123/cloudautostrm"
    assert h["github_url"] == "https://github.com/hufangchao123/cloudautostrm"

    fake_cur = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))

    # 1) GitHub Release 有更新版本 -> update_available
    monkeypatch.setattr(
        health_route.requests,
        "get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: {
                "tag_name": "v9.99.0",
                "name": "v9.99.0",
                "html_url": "https://github.com/hufangchao123/cloudautostrm/releases/tag/v9.99.0",
                "body": "new features",
                "published_at": "2026-12-01T12:00:00Z",
            },
        ),
    )
    out_up = health_route.check_github_version(refresh=True, db=db_session, current=fake_cur)
    assert out_up["ok"] is True
    assert out_up["status"] == "update_available"
    assert out_up["has_update"] is True
    assert out_up["latest_version"] == "v9.99.0"

    # 2) Release 404 时自动回退读取 Tags（同版本 -> up_to_date）
    def fake_tags_get(url, **kw):
        if "/releases/latest" in url:
            return SimpleNamespace(status_code=404, text="{}", json=lambda: {})
        return SimpleNamespace(status_code=200, text="[]", json=lambda: [{"name": APP_VERSION}])

    monkeypatch.setattr(health_route.requests, "get", fake_tags_get)
    out_same = health_route.check_github_version(refresh=True, db=db_session, current=fake_cur)
    assert out_same["ok"] is True
    assert out_same["status"] == "up_to_date"
    assert out_same["has_update"] is False

    # 3) 网络异常时绝不伪绿 -> ok=False, status=error
    monkeypatch.setattr(
        health_route.requests,
        "get",
        lambda url, **kw: (_ for _ in ()).throw(RuntimeError("connect timeout")),
    )
    out_err = health_route.check_github_version(refresh=True, db=db_session, current=fake_cur)
    assert out_err["ok"] is False
    assert out_err["status"] == "error"
    assert out_err["has_update"] is False


def test_v23712_juying_re0_main_switch_disables_auto_checkin(db_session, monkeypatch):
    from app.services import resource_search

    # 1) 开启聚影 & RE0 并配置凭据与自动签到
    resource_search.update_source(
        db_session,
        "juying",
        {"enabled": True, "checkin_enabled": True, "token": "jy_test_key"},
    )
    resource_search.update_source(
        db_session,
        "re0",
        {"enabled": True, "checkin_enabled": True, "token": "re0_test_cookie"},
    )
    db_session.commit()

    # 2) 关闭聚影主开关（即使 payload 未显式传 checkin_enabled=False 或传 True）→ 必须联动关闭 checkin_enabled
    resource_search.update_source(
        db_session,
        "juying",
        {"enabled": False, "checkin_enabled": True},
    )
    resource_search.update_source(
        db_session,
        "re0",
        {"enabled": False},
    )
    db_session.commit()

    sources = {s["key"]: s for s in resource_search.list_sources(db_session)}
    assert sources["juying"]["enabled"] is False
    assert sources["juying"]["checkin_enabled"] is False
    assert sources["re0"]["enabled"] is False
    assert sources["re0"]["checkin_enabled"] is False

    # 3) 即使历史存量 DB 里 enabled=False 但 config_json 仍残留 checkin_enabled=True，定时调度也必须跳过不发请求
    rows = resource_search.ensure_default_sources(db_session)
    j_cfg = json.loads(rows["juying"].config_json or "{}")
    j_cfg["checkin_enabled"] = True
    rows["juying"].config_json = json.dumps(j_cfg)
    rows["juying"].enabled = False
    r_cfg = json.loads(rows["re0"].config_json or "{}")
    r_cfg["checkin_enabled"] = True
    rows["re0"].config_json = json.dumps(r_cfg)
    rows["re0"].enabled = False
    db_session.commit()

    called = []
    monkeypatch.setattr(resource_search, "checkin_juying_source", lambda *a, **kw: called.append("juying") or {"ok": True})
    monkeypatch.setattr(resource_search, "checkin_re0_source", lambda *a, **kw: called.append("re0") or {"ok": True})

    out = resource_search.run_due_site_checkins(db_session)
    assert called == []
    assert out["juying"] == {"skipped": True, "reason": "source_disabled"}
    assert out["re0"] == {"skipped": True, "reason": "source_disabled"}


def test_v23712_github_version_check_403_fallback_to_web_and_atom(db_session, monkeypatch):
    from app.api.routes import health as health_route
    from app.core.version import APP_VERSION

    health_route.clear_version_check_cache()
    fake_cur = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"))

    # 1) api.github.com 返回 403 限流 → 自动回退 github.com/releases/latest 302 重定向
    def fake_403_then_302(url, **kw):
        if "api.github.com" in url:
            return SimpleNamespace(
                status_code=403,
                text='{"message":"API rate limit exceeded"}',
                json=lambda: {"message": "API rate limit exceeded"},
                headers={},
            )
        if url.endswith("/releases/latest"):
            assert kw.get("allow_redirects") is False
            return SimpleNamespace(
                status_code=302,
                text="",
                headers={"Location": "https://github.com/hufangchao123/cloudautostrm/releases/tag/v9.88.1"},
            )
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(health_route.requests, "get", fake_403_then_302)
    res1 = health_route.check_github_version(refresh=True, db=db_session, current=fake_cur)
    assert res1["ok"] is True
    assert res1["status"] == "update_available"
    assert res1["has_update"] is True
    assert res1["latest_version"] == "v9.88.1"
    assert res1["release_url"].endswith("/releases/tag/v9.88.1")

    # 2) api 403 + releases/latest 跳回 /releases（无正式 Release）→ 回退 tags.atom 读最新标签
    atom_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry><title>{APP_VERSION}</title><updated>2026-12-01T14:00:00Z</updated></entry>
      <entry><title>v2.37.0</title><updated>2026-11-30T10:00:00Z</updated></entry>
    </feed>"""

    def fake_403_then_atom(url, **kw):
        if "api.github.com" in url:
            return SimpleNamespace(status_code=403, text="{}", json=lambda: {"message": "rate limit"}, headers={})
        if url.endswith("/releases/latest"):
            return SimpleNamespace(
                status_code=302,
                text="",
                headers={"Location": "https://github.com/hufangchao123/cloudautostrm/releases"},
            )
        if url.endswith("/tags.atom"):
            return SimpleNamespace(status_code=200, text=atom_xml, headers={})
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(health_route.requests, "get", fake_403_then_atom)
    res2 = health_route.check_github_version(refresh=True, db=db_session, current=fake_cur)
    assert res2["ok"] is True
    assert res2["status"] == "up_to_date"
    assert res2["has_update"] is False
    assert res2["latest_version"] == APP_VERSION

    # 3) 空 tags.atom → no_release（不报错）
    empty_atom = '<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'

    def fake_empty_atom(url, **kw):
        if "api.github.com" in url:
            return SimpleNamespace(status_code=403, text="{}", json=lambda: {"message": "rate limit"}, headers={})
        if url.endswith("/releases/latest"):
            return SimpleNamespace(status_code=302, text="", headers={"Location": "https://github.com/hufangchao123/cloudautostrm/releases"})
        if url.endswith("/tags.atom"):
            return SimpleNamespace(status_code=200, text=empty_atom, headers={})
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(health_route.requests, "get", fake_empty_atom)
    res3 = health_route.check_github_version(refresh=True, db=db_session, current=fake_cur)
    assert res3["ok"] is True
    assert res3["status"] == "no_release"
    assert res3["has_update"] is False


def test_v23712_d51_cloud189_trash_soft_delete_and_native_view_clean(db_session, monkeypatch):
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter

    acc = DriveAccount(
        name="天翼D51测试",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=abc",
        config_json=json.dumps({"ssoncookie": "abc", "protocol": "pc"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()

    adapter = Cloud189Adapter(cookie="", no_login=True)
    monkeypatch.setattr(
        adapter,
        "recycle_list",
        lambda page=1, size=50: [
            {
                "record_id": "rec_189_1",
                "id": "rec_189_1",
                "fid": "rec_189_1",
                "file_name": "demo.mkv",
                "size": 1024 * 1024,
                "is_dir": False,
                "dtime": 1764500000,
                "last_op_time": "2026-12-01 10:00:00",
                "path_str": "/电影",
            }
        ],
    )
    cleaned_calls = []
    monkeypatch.setattr(
        adapter,
        "recycle_clean",
        lambda record_ids=None, password="": cleaned_calls.append(record_ids) or {
            "code": 0,
            "message": "已彻底清理天翼原生回收站 1 项",
            "data": {"cleaned": 1},
        },
    )

    # 1) 默认 scope="auto" 仍保持软删隔离区（/_回收），同时声明 native_recycle_available=True
    res_auto = drive_trash.list_drive_trash(db_session, account_id=acc.id, scope="auto", adapter_override=adapter)
    assert res_auto["ok"] is True
    assert res_auto["supported"] is True
    assert res_auto["source"] == "soft_delete"
    assert res_auto["native_recycle_available"] is True
    assert res_auto["soft_delete_available"] is True
    assert res_auto["restorable"] is True

    # 2) scope="native" 列出天翼官方原生回收站，并诚实标明 restorable=False, cleanable=True
    res_native = drive_trash.list_drive_trash(db_session, account_id=acc.id, scope="native", adapter_override=adapter)
    assert res_native["ok"] is True
    assert res_native["source"] == "native"
    assert res_native["restorable"] is False
    assert res_native["cleanable"] is True
    assert len(res_native["items"]) == 1
    assert res_native["items"][0]["record_id"] == "rec_189_1"
    assert res_native["items"][0]["src_path"] == "/电影"

    # 3) clean_drive_native_recycle 必须 confirm=True 否则 400 DRIVE_TRASH_CONFIRM_REQUIRED
    with pytest.raises(ApiError) as ei:
        drive_trash.clean_drive_native_recycle(db_session, account_id=acc.id, record_ids=["rec_189_1"], confirm=False, adapter_override=adapter)
    assert ei.value.code == "DRIVE_TRASH_CONFIRM_REQUIRED"

    res_clean = drive_trash.clean_drive_native_recycle(
        db_session, account_id=acc.id, record_ids=["rec_189_1"], confirm=True, adapter_override=adapter
    )
    assert res_clean["ok"] is True
    assert res_clean["cleaned"] == 1
    assert cleaned_calls == [["rec_189_1"]]


def test_v23713_sync_mediainfo_from_emby_and_probe_missing(db_session, tmp_path, monkeypatch):
    from app.models.media_post import ExternalMediaTarget
    from app.services import library_health, mediainfo_sync

    # 1) 构造本地 STRM 目录树（2 个视频 .strm）
    strm_root = tmp_path / "strm"
    mv_dir = strm_root / "电影" / "外语电影" / "沙丘2 (2024)"
    tv_dir = strm_root / "电视剧" / "日韩剧" / "冬季 (2026)" / "Season 01"
    mv_dir.mkdir(parents=True)
    tv_dir.mkdir(parents=True)
    mv_strm = mv_dir / "沙丘2.2024.strm"
    tv_strm = tv_dir / "冬季.S01E01.strm"
    mv_strm.write_text("http://127.0.0.1:5116/dl2/quark/a.mkv\n", encoding="utf-8")
    tv_strm.write_text("http://127.0.0.1:5116/dl2/189/b.mkv\n", encoding="utf-8")

    # 2) 配置 1 个启用中的 Emby 目标
    tgt = ExternalMediaTarget(
        name="主Emby",
        kind="emby",
        url="http://192.168.9.117:8096",
        token="emby_secret_token",
        enabled=True,
    )
    db_session.add(tgt)
    db_session.commit()

    monkeypatch.setattr(mediainfo_sync, "validate_outbound_url", lambda u: None)
    monkeypatch.setattr(
        mediainfo_sync,
        "emby_libraries",
        lambda url, token, timeout: [
            {"id": "lib1", "name": "电影与剧集", "locations": ["/media/strm/cloudautostrm"]},
        ],
    )
    monkeypatch.setattr(
        mediainfo_sync,
        "_emby_items_with_media_sources",
        lambda url, token, lib_id, timeout: [
            {
                "Id": "item_mv_1",
                "Path": "/media/strm/cloudautostrm/电影/外语电影/沙丘2 (2024)/沙丘2.2024.strm",
                "MediaSources": [
                    {
                        "Container": "mkv",
                        "Size": 18_000_000_000,
                        "Bitrate": 16_500_000,
                        "RunTimeTicks": 99_600_000_000,
                        "MediaStreams": [
                            {"Type": "Video", "Codec": "hevc", "Width": 3840, "Height": 2160},
                            {"Type": "Subtitle", "Codec": "subrip", "Language": "chi", "DisplayTitle": "简体中文"},
                        ],
                    }
                ],
            },
            {
                # 尚未在 Emby 探测的剧集（无 MediaSources/Bitrate）
                "Id": "item_tv_1",
                "Path": "/media/strm/cloudautostrm/电视剧/日韩剧/冬季 (2026)/Season 01/冬季.S01E01.strm",
                "MediaSources": [],
            },
        ],
    )

    # 默认模式（probe_missing=False，零网盘请求）：沙丘2 写入，冬季统计到 unprobed_in_emby
    res1 = mediainfo_sync.sync_mediainfo_from_emby(
        db_session,
        root="/媒体库",
        probe_missing=False,
        rescan_health=True,
        strm_root_override=str(strm_root),
    )
    assert res1["ok"] is True
    assert res1["written"] == 1
    assert res1["unprobed_in_emby"] == 1
    assert res1["probed_count"] == 0
    assert res1["rescanned"] is True

    mv_mi = mv_dir / "沙丘2.2024-mediainfo.json"
    assert mv_mi.exists()
    parsed = library_health._parse_mediainfo_file(mv_mi)
    assert parsed is not None
    assert parsed["width"] == 3840 and parsed["height"] == 2160
    assert parsed["bit_rate"] == 16_500_000
    assert parsed["subtitle_count"] == 1

    # 3) 开启 probe_missing=True：已有的沙丘2跳过，仅对冬季触发 Emby PlaybackInfo 探测并回写
    probe_calls: list[str] = []
    monkeypatch.setattr(mediainfo_sync, "_emby_pick_admin_user_id", lambda url, token, timeout: "admin_uid_1")
    monkeypatch.setattr(
        mediainfo_sync,
        "_emby_probe_item_media_sources",
        lambda url, token, uid, item_id, timeout: probe_calls.append(item_id)
        or [
            {
                "Container": "mkv",
                "Size": 1_600_000_000,
                "Bitrate": 5_200_000,
                "RunTimeTicks": 27_000_000_000,
                "MediaStreams": [
                    {"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080},
                    {"Type": "Subtitle", "Codec": "ass", "Language": "chi"},
                ],
            }
        ],
    )

    res2 = mediainfo_sync.sync_mediainfo_from_emby(
        db_session,
        root="/媒体库",
        probe_missing=True,
        max_probe=15,
        rescan_health=True,
        strm_root_override=str(strm_root),
    )
    assert res2["ok"] is True
    assert res2["skipped_existing"] == 1
    assert res2["probed_count"] == 1
    assert res2["probed_success"] == 1
    assert res2["written"] == 1
    assert res2["unprobed_in_emby"] == 0
    assert probe_calls == ["item_tv_1"]
    assert (tv_dir / "冬季.S01E01-mediainfo.json").exists()


def test_v23713_telegram_bot_proxy_fallback_masking_and_logs(db_session, monkeypatch):
    from app.api.routes import telegram as tg_route
    from app.core import outbound
    from app.services.notifications.settings import update_notification_setting
    from app.services.telegram_bot.client import TelegramBotClient
    from app.services.telegram_bot.config import (
        humanize_telegram_error,
        load_telegram_bot_config,
        sanitize_telegram_error,
    )
    from app.services.telegram_bot.session_store import mark_poll_error

    # 1) Token 脱敏 + 中文诊断翻译
    raw_err = "HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded with url: /bot9098108756:AAG3SecretTokenXYZ/getUpdates (Errno 101 Network unreachable)"
    masked = sanitize_telegram_error(raw_err)
    assert "AAG3SecretTokenXYZ" not in masked
    assert "/bot***/getUpdates" in masked
    assert "代理" in humanize_telegram_error(raw_err)
    assert "/start" in humanize_telegram_error("Bad Request: chat not found")

    # 2) 未单独配 TG_PROXY 时自动继承全局出站代理
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": True, "url": "http://192.168.9.122:7890", "scope": ["tmdb"]},
    )
    update_notification_setting(
        db_session,
        config={
            "__channel_enabled": {"telegram": True},
            "TG_BOT_TOKEN": "123456:SecretTokenDemo",
            "TG_USER_ID": "998877",
            "TG_API_HOST": "https://api.telegram.org",
            "TG_PROXY_HOST": "",
            "TG_PROXY_PORT": "",
        },
    )
    db_session.commit()

    cfg = load_telegram_bot_config(db_session)
    assert cfg.proxy_source == "outbound_proxy"
    assert "192.168.9.122:7890" in cfg.proxy_summary
    client = TelegramBotClient(cfg)
    assert client._proxies() == {"http": "http://192.168.9.122:7890", "https": "http://192.168.9.122:7890"}

    # 3) mark_poll_error 自动脱敏 + GET /bot/status 返回 healthy=False 与 last_error_hint
    mark_poll_error(db_session, raw_err)
    db_session.commit()
    st = tg_route.get_telegram_bot_status_api(db=db_session)
    assert st["healthy"] is False
    assert "AAG3SecretTokenXYZ" not in (st["last_error"] or "")
    assert st["last_error_hint"]

    # 4) POST /bot/test 两步诊断（getMe 成功、sendMessage 报 chat not found）+ 写入 GET /telegram/logs
    monkeypatch.setattr(TelegramBotClient, "get_me", lambda self: {"username": "demo_strm_bot", "first_name": "Demo"})
    monkeypatch.setattr(
        TelegramBotClient,
        "send_message",
        lambda self, **kw: (_ for _ in ()).throw(RuntimeError("Bad Request: chat not found")),
    )
    res_test = tg_route.post_telegram_bot_test_api(db=db_session)
    assert res_test["ok"] is False
    assert res_test["step"] == "sendMessage"
    assert res_test["bot_username"] == "demo_strm_bot"
    assert "/start" in res_test["message"]

    logs_out = tg_route.get_telegram_logs_api(limit=20, db=db_session)
    assert len(logs_out["items"]) >= 1
    assert logs_out["items"][0]["action"] == "bot_test"
    assert logs_out["items"][0]["status"] == "failed"
    assert "SecretToken" not in logs_out["items"][0]["summary"]


def test_v23713_tg_ai_menu_and_wecom_agent_crypto_callback(db_session, monkeypatch):
    from app.services import im_agent_bridge, wecom_agent
    from app.services.telegram_bot.formatters import home_keyboard

    # 1) TG 首页菜单包含 AI 智能体、STRM、媒体库健康与 115 离线快捷入口
    kb = home_keyboard()
    all_texts = [btn["text"] for row in kb["inline_keyboard"] for btn in row]
    assert any("AI 智能体" in t for t in all_texts)
    assert any("STRM" in t for t in all_texts)
    assert any("媒体库健康" in t for t in all_texts)
    assert any("115 离线" in t for t in all_texts)

    # 2) 企业微信官方 WXBizMsgCrypt AES-256-CBC 加解密 + SHA1 验签 + URL 校验
    aes_key_43 = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
    corp_id = "ww_test_corp_01"
    cb_token = "wecom_cb_tok_99"
    wecom_agent.save_wecom_agent_config(
        db_session,
        {
            "enabled": True,
            "corp_id": corp_id,
            "corp_secret": "sec_test_123",
            "agent_id": "1000002",
            "token": cb_token,
            "encoding_aes_key": aes_key_43,
            "allowed_users": ["chao"],
        },
    )
    db_session.commit()

    masked = wecom_agent.mask_wecom_agent_config(wecom_agent.load_wecom_agent_config(db_session))
    assert masked["enabled"] is True
    assert masked["corp_secret"] == "***"
    assert masked["token"] == "***"
    assert masked["encoding_aes_key"] == "***"
    assert masked["callback_path"] == "/api/inbound/wecom"

    # GET URL 校验
    ts, nonce, echo_plain = "1733060000", "nonce123", "echo_hello_wecom"
    echo_enc = wecom_agent.encrypt_wecom_message(aes_key_43, corp_id, echo_plain)
    sig = wecom_agent.compute_wecom_signature(cb_token, ts, nonce, echo_enc)
    assert wecom_agent.verify_wecom_callback_url(
        db_session, msg_signature=sig, timestamp=ts, nonce=nonce, echostr=echo_enc
    ) == echo_plain

    # 3) POST 加密文本消息 → 调用 AI 智能体并回推（含审批指令格式化与 MsgId 去重）
    sent_replies: list[tuple[str, str]] = []
    monkeypatch.setattr(
        wecom_agent,
        "send_wecom_app_text",
        lambda cfg, to_user, content, timeout=15: sent_replies.append((to_user, content)) or {"ok": True},
    )
    monkeypatch.setattr(
        wecom_agent,
        "run_im_agent_chat",
        lambda db, channel, peer_id, text, reset=False: {
            "ok": True,
            "session_id": 1,
            "reply": f"已收到：{text}",
            "pending_approvals": [{"id": 7, "title": "触发增量 STRM", "risk_level": "medium", "summary": "共 3 项"}],
            "error_code": None,
        },
    )

    inner_xml = (
        "<xml><ToUserName><![CDATA[ww_test_corp_01]]></ToUserName>"
        "<FromUserName><![CDATA[chao]]></FromUserName>"
        "<CreateTime>1733060001</CreateTime>"
        "<MsgType><![CDATA[text]]></MsgType>"
        "<Content><![CDATA[帮我看看媒体库健康状态]]></Content>"
        "<MsgId>9988776655</MsgId></xml>"
    )
    enc_xml = wecom_agent.encrypt_wecom_message(aes_key_43, corp_id, inner_xml)
    post_sig = wecom_agent.compute_wecom_signature(cb_token, ts, nonce, enc_xml)
    outer_xml = f"<xml><Encrypt><![CDATA[{enc_xml}]]></Encrypt></xml>"

    out1 = wecom_agent.handle_wecom_callback_post(
        db_session, msg_signature=post_sig, timestamp=ts, nonce=nonce, body_xml=outer_xml, sync_for_test=True
    )
    assert out1["ok"] is True and out1["action"] == "queued"
    assert len(sent_replies) == 1
    assert sent_replies[0][0] == "chao"
    assert "帮我看看媒体库健康状态" in sent_replies[0][1]
    assert "同意 7" in sent_replies[0][1]

    # 同一 MsgId 重复投递自动去重
    out_dup = wecom_agent.handle_wecom_callback_post(
        db_session, msg_signature=post_sig, timestamp=ts, nonce=nonce, body_xml=outer_xml, sync_for_test=True
    )
    assert out_dup["action"] == "duplicate"
    assert len(sent_replies) == 1

    # 审批文本格式化检查（P0 安全策略：高危操作强制去 Web 管理台手动批准，中危才允许 IM 按钮批准）
    tg_high = im_agent_bridge.format_im_agent_reply(
        {"reply": "准备执行", "pending_approvals": [{"id": 9, "title": "删除", "risk_level": "high", "summary": ""}]},
        channel="telegram",
    )
    assert "Web 管理台手动批准" in tg_high
    tg_med = im_agent_bridge.format_im_agent_reply(
        {"reply": "准备执行", "pending_approvals": [{"id": 10, "title": "刷新缓存", "risk_level": "medium", "summary": ""}]},
        channel="telegram",
    )
    assert "批准执行" in tg_med


def test_v23713_telegram_user_monitor_save_preserves_session_string(db_session):
    from app.services import telegram_user_monitor as tum

    # 1) 模拟已通过验证码登录并写入 session_string 与 api_hash
    raw = tum.default_user_monitor_config()
    raw.update(
        {
            "api_id": "19596870",
            "api_hash": "real_secret_api_hash_xyz",
            "phone": "+8613800138000",
            "session_string": "1BVtsOHoBu_fake_telethon_session_string_valid",
            "proxy_scheme": "http",
            "proxy_host": "192.168.9.123",
            "proxy_port": "7890",
        }
    )
    tum._save_raw_user_monitor_config(db_session, raw)
    db_session.commit()

    # 2) 模拟前端点击「保存监控配置并生效」（payload 不含 session_string，api_hash 可能是脱敏占位或留空）
    res = tum.update_user_monitor_config(
        db_session,
        {
            "enabled": True,
            "api_id": "19596870",
            "api_hash": "",
            "phone": "+8613800138000",
            "proxy_scheme": "http",
            "proxy_host": "192.168.9.123",
            "proxy_port": "7890",
            "monitored_chats": [{"id": "-1002245898899", "title": "115资源频道", "type": "channel", "enabled": True}],
        },
    )
    db_session.commit()

    assert res["logged_in"] is True
    assert res["enabled"] is True
    assert len(res["monitored_chats"]) == 1

    # 3) 刷新重新读取配置与状态，session_string 与 api_hash 均完整保留，绝不丢失登录态
    reloaded_raw = tum._load_raw_user_monitor_config(db_session)
    assert reloaded_raw["session_string"] == "1BVtsOHoBu_fake_telethon_session_string_valid"
    assert reloaded_raw["api_hash"] == "real_secret_api_hash_xyz"
    reloaded_masked = tum.get_user_monitor_config(db_session)
    assert reloaded_masked["logged_in"] is True


def test_v23713_uc_web_qrcode_auth_flow(monkeypatch):
    """v2.37.13: UC 网盘官方网页扫码登录（api.open.uc.cn + su.uc.cn/1_n0ZCv -> drive.uc.cn/account/info + pc-api.uc.cn 预热 __puus）。"""
    import requests
    from app.api.routes.drive_accounts import _resolve_qrcode_auth_adapter
    from app.extensions.adapters.uc_adapter import UCAdapter

    # 1) 路由解析自动优先选择 standard（网页扫码获取完整 Cookie），而不是 tv
    cls, mode = _resolve_qrcode_auth_adapter("uc")
    assert cls is UCAdapter
    assert mode == "standard"

    # 2) start_qrcode_auth 生成官方 su.uc.cn/1_n0ZCv 二维码与 SVG 图片
    fake_tok = MagicMock()
    fake_tok.raise_for_status.return_value = None
    fake_tok.json.return_value = {
        "status": 2000000,
        "message": "ok",
        "data": {"members": {"token": "sta_uc_test_token_123"}},
    }
    with patch("app.extensions.adapters.uc_adapter.requests.Session.get", return_value=fake_tok):
        started = UCAdapter.start_qrcode_auth()
    assert started["success"] is True
    sdata = started["data"]
    assert sdata["auth_mode"] == "web"
    assert sdata["qrcode_image"].startswith("data:image/svg+xml;base64,")
    assert "https://su.uc.cn/1_n0ZCv" in sdata["qrcode_text"]
    assert "token=sta_uc_test_token_123" in sdata["qrcode_text"]
    assert "client_id=381" in sdata["qrcode_text"]
    meta = sdata["_session_meta"]

    # 3) poll_qrcode_auth：未扫码返回 WAITING，过期返回 EXPIRED，确认后自动换取含 __puus/__pus 的网页 Cookie
    fake_wait = MagicMock()
    fake_wait.raise_for_status.return_value = None
    fake_wait.json.return_value = {"status": 50004001, "message": "Query result is empty"}
    with patch("app.extensions.adapters.uc_adapter.requests.get", return_value=fake_wait):
        res_wait = UCAdapter.poll_qrcode_auth(meta)
    assert res_wait["success"] is True
    assert res_wait["data"]["status"] == "WAITING"

    fake_exp = MagicMock()
    fake_exp.raise_for_status.return_value = None
    fake_exp.json.return_value = {"status": 50004002, "message": "Token expired"}
    with patch("app.extensions.adapters.uc_adapter.requests.get", return_value=fake_exp):
        res_exp = UCAdapter.poll_qrcode_auth(meta)
    assert res_exp["success"] is True
    assert res_exp["data"]["status"] == "EXPIRED"

    fake_ok = MagicMock()
    fake_ok.raise_for_status.return_value = None
    fake_ok.json.return_value = {
        "status": 2000000,
        "message": "ok",
        "data": {"members": {"service_ticket": "st_uc_confirmed_999"}},
    }
    fake_jar = requests.Session()
    fake_jar.cookies.set("__pus", "uc_pus_val", domain=".uc.cn")
    fake_jar.cookies.set("__puus", "uc_puus_val", domain="pc-api.uc.cn")
    fake_jar.cookies.set("__uid", "uc_uid_val", domain=".uc.cn")

    def _fake_exchange(st, initial_cookies=None):
        assert st == "st_uc_confirmed_999"
        return UCAdapter._assemble_web_cookie_string(fake_jar.cookies)

    with (
        patch("app.extensions.adapters.uc_adapter.requests.get", return_value=fake_ok),
        patch.object(UCAdapter, "_exchange_web_service_ticket", side_effect=_fake_exchange),
    ):
        res_ok = UCAdapter.poll_qrcode_auth(meta)
    assert res_ok["success"] is True
    assert res_ok["data"]["status"] == "CONFIRMED"
    cookie_str = res_ok["data"]["config_patch"]["cookie"]
    assert "__puus=uc_puus_val" in cookie_str
    assert "__pus=uc_pus_val" in cookie_str
    assert "__uid=uc_uid_val" in cookie_str


def test_v23714_quark_get_download_url_no_nameerror_and_proxy_head_fallback():
    """v2.37.14: 1) QuarkAdapter.get_download_url 正常 import re；2) proxy_stream_response HEAD 已知大小直出 & 上游拒绝 HEAD 时回退 1B GET Range。"""
    import asyncio
    from contextlib import asynccontextmanager
    from starlette.requests import Request
    from app.extensions.adapters.quark_adapter import QuarkAdapter
    from app.services import dl2_stream_proxy

    # 1) QuarkAdapter.resolve_download_by_path 不再因缺少 import re 报 NameError
    qa = QuarkAdapter(cookie="__puus=abc", no_login=True)
    with (
        patch.object(
            qa,
            "ls_dir",
            side_effect=[
                {"code": 0, "data": {"list": [{"file_name": "电影", "dir": True, "fid": "dir_1"}]}},
                {"code": 0, "data": {"list": [{"file_name": "test.mkv", "dir": False, "fid": "fid_123"}]}},
            ],
        ),
        patch.object(
            qa,
            "get_download_info_by_fid",
            return_value={"url": "https://cdn.quark.test/v.mkv", "size": 2048, "headers": {"Cookie": "__puus=abc"}},
        ),
    ):
        info = qa.resolve_download_by_path("//电影//test.mkv")
    assert info["url"] == "https://cdn.quark.test/v.mkv"
    assert info["headers"]["Cookie"] == "__puus=abc"

    def _make_req(headers=None):
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        return Request({"type": "http", "method": "HEAD", "path": "/dl2/uc/sample.mkv", "headers": raw_headers})

    # 2) proxy HEAD 已知 file_size 时零上游请求直出 200 + Content-Length
    resp_meta = asyncio.run(
        dl2_stream_proxy.proxy_stream_response(
            _make_req(),
            drive_key="uc",
            clean_path="sample.mkv",
            fid="f1",
            upstream_url="https://cdn.uc.test/sample.mkv",
            upstream_headers=(),
            extra_headers={"X-Test": "1"},
            is_head=True,
            file_size=186678707,
        )
    )
    assert resp_meta.status_code == 200
    assert resp_meta.headers["content-length"] == "186678707"
    assert resp_meta.headers["x-dl2-range-cache"] == "meta"

    # 3) proxy HEAD 未知大小且上游 HEAD 返 502 时自动回退 1 字节 GET Range: bytes=0-0 返回 200 + Content-Length
    class _FakeClient:
        async def request(self, method, url, headers=None):
            r = MagicMock()
            r.status_code = 502
            r.headers = {}
            return r

        @asynccontextmanager
        async def stream(self, method, url, headers=None):
            assert method == "GET"
            assert headers.get("Range") == "bytes=0-0"
            r = MagicMock()
            r.status_code = 206
            r.headers = {"content-range": "bytes 0-0/186678707", "content-type": "video/mp4"}
            yield r

    auth_called = {"n": 0}
    with patch.object(dl2_stream_proxy, "_get_async_client", return_value=_FakeClient()):
        resp_fb = asyncio.run(
            dl2_stream_proxy.proxy_stream_response(
                _make_req(),
                drive_key="uc",
                clean_path="sample.mp4",
                fid="f1",
                upstream_url="https://cdn.uc.test/sample.mp4",
                upstream_headers=(),
                extra_headers={},
                is_head=True,
                file_size=None,
                on_auth_error=lambda: auth_called.__setitem__("n", auth_called["n"] + 1),
            )
        )
    assert resp_fb.status_code == 200
    assert resp_fb.headers["content-length"] == "186678707"
    assert resp_fb.headers["x-dl2-range-cache"] == "head_fallback"
    assert auth_called["n"] == 0


def test_v23715_telegram_commands_and_chat_reply_as_new_messages(db_session, monkeypatch):
    """v2.37.15: Telegram Bot 收到新 /命令 或文字时一律发送新消息回复（不静默修改旧顶部控制台），且空闲发自然语言直连 AI 智能体。"""
    from types import SimpleNamespace
    from app.services.telegram_bot import handlers as tg_handlers
    from app.services.telegram_bot.config import TelegramBotConfig
    from app.services.telegram_bot.session_store import save_session_data

    # 预先写入一条旧的历史控制台 last_message_id=101
    save_session_data(db_session, chat_id=99999, user_id=99999, scene="home", step="idle", context={}, last_message_id=101)
    db_session.commit()

    sent_calls = []
    edited_calls = []
    next_mid = {"v": 200}

    class _FakeClient:
        def send_message(self, *, chat_id, text, reply_markup=None):
            next_mid["v"] += 1
            sent_calls.append({"chat_id": chat_id, "text": text, "mid": next_mid["v"]})
            return {"message_id": next_mid["v"]}

        def edit_message_text(self, *, chat_id, message_id, text, reply_markup=None):
            edited_calls.append({"chat_id": chat_id, "message_id": message_id, "text": text})
            return {"message_id": message_id}

    cfg = TelegramBotConfig(
        token="123:abc",
        user_id=99999,
        api_host="https://api.telegram.org",
        channel_enabled=True,
        proxy_scheme="",
        proxy_host="",
        proxy_port="",
        proxy_auth="",
    )
    handler = tg_handlers.TelegramBotHandler(config=cfg, client=_FakeClient())

    class _SessionCtx:
        def __enter__(self):
            return db_session

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(tg_handlers, "SessionLocal", lambda: _SessionCtx())

    # 1) 用户发 /menu 和 /ai 时，必须发新消息（不能编辑旧的 101）
    handler._handle_message({"chat": {"id": 99999}, "from": {"id": 99999}, "text": "/menu", "message_id": 500})
    handler._handle_message({"chat": {"id": 99999}, "from": {"id": 99999}, "text": "/ai", "message_id": 501})
    assert len(edited_calls) == 0
    assert len(sent_calls) == 2
    assert "控制台已就绪" in sent_calls[0]["text"]
    assert "AI 智能体对话模式" in sent_calls[1]["text"]

    # 2) 回到 idle 状态后，直接发自然语言（已配置 AI 时）直接触发 AI 对话并发送新消息，不再静默改旧控制台
    save_session_data(db_session, chat_id=99999, user_id=99999, scene="home", step="idle", context={}, last_message_id=202)
    db_session.commit()
    ai_called = []
    monkeypatch.setattr(
        "app.services.ai_agent.config.load_agent_config",
        lambda _db: SimpleNamespace(enabled=True, available=True, effective_model="glm-test"),
    )
    monkeypatch.setattr(handler, "_run_ai_chat_async", lambda _db, cid, txt, reset=False: ai_called.append((cid, txt, reset)))
    handler._handle_message({"chat": {"id": 99999}, "from": {"id": 99999}, "text": "帮我看下今天任务状态", "message_id": 502})
    assert ai_called == [(99999, "帮我看下今天任务状态", False)]
    assert len(edited_calls) == 0


def test_d52_mediainfo_field_merge_dry_run_and_probe_decouple(db_session, tmp_path, monkeypatch):
    """D-52: 1) 已存在但缺 bit_rate 的 sidecar 按字段补全（保留自定义字段）；2) dry_run 严格只读不落盘；3) probe_missing 与 overwrite 解耦。"""
    from app.models.media_post import ExternalMediaTarget
    from app.services import mediainfo_sync

    strm_root = tmp_path / "strm"
    movie_dir = strm_root / "电影" / "D52测试 (2025)"
    movie_dir.mkdir(parents=True, exist_ok=True)
    s1 = movie_dir / "D52测试.strm"
    s2 = movie_dir / "D52完整.strm"
    s1.write_text("http://127.0.0.1:5116/dl2/189/a.mkv", encoding="utf-8")
    s2.write_text("http://127.0.0.1:5116/dl2/189/b.mkv", encoding="utf-8")

    # s1 已有不完整侧车（缺 bit_rate，仅含自定义字段和 duration）；s2 已有完整侧车（含有效 bit_rate）
    sc1 = movie_dir / "D52测试-mediainfo.json"
    sc2 = movie_dir / "D52完整-mediainfo.json"
    sc1.write_text(json.dumps({"duration": 7200.0, "custom_tag": "keep_me"}), encoding="utf-8")
    sc2.write_text(json.dumps({"bit_rate": 12000000, "width": 1920, "height": 1080}), encoding="utf-8")

    tgt = ExternalMediaTarget(name="Emby-D52", kind="emby", url="http://127.0.0.1:8096", token="tok_d52", enabled=True)
    db_session.add(tgt)
    db_session.commit()

    monkeypatch.setattr(mediainfo_sync, "validate_outbound_url", lambda _u: None)
    monkeypatch.setattr(mediainfo_sync, "emby_libraries", lambda *_a: [{"id": "lib1", "name": "电影", "locations": ["/media"]}])
    # Emby 缓存中 s1 尚未探测出码率（仅含时长），需 probe_missing 触发 PlaybackInfo 才能拿到 bit_rate
    monkeypatch.setattr(
        mediainfo_sync,
        "_emby_items_with_media_sources",
        lambda *_a: [
            {"Id": "item_1", "Path": "/media/电影/D52测试 (2025)/D52测试.strm", "MediaSources": [{"RunTimeTicks": 72000000000}]},
            {"Id": "item_2", "Path": "/media/电影/D52测试 (2025)/D52完整.strm", "MediaSources": [{"Bitrate": 15000000}]},
        ],
    )
    monkeypatch.setattr(mediainfo_sync, "_emby_pick_admin_user_id", lambda *_a: "admin_1")
    probe_calls = []

    def _fake_probe(_url, _tok, _uid, item_id, _timeout):
        probe_calls.append(item_id)
        return [
            {
                "Bitrate": 9800000,
                "RunTimeTicks": 72000000000,
                "MediaStreams": [{"Type": "Video", "Width": 1920, "Height": 1080, "Codec": "hevc", "BitRate": 9500000}],
            }
        ]

    monkeypatch.setattr(mediainfo_sync, "_emby_probe_item_media_sources", _fake_probe)

    # 1) dry_run=True：严格只读不落盘、不发 PlaybackInfo 探测、不改 s1
    res_dry = mediainfo_sync.sync_mediainfo_from_emby(
        db_session,
        overwrite=False,
        probe_missing=True,
        dry_run=True,
        rescan_health=False,
        strm_root_override=str(strm_root),
    )
    assert res_dry["ok"] is True
    assert res_dry["dry_run"] is True
    assert res_dry["written"] == 0
    assert res_dry["skipped_existing"] == 1
    assert res_dry["incomplete_existing"] == 1
    assert len(probe_calls) == 0
    assert "bit_rate" not in json.loads(sc1.read_text(encoding="utf-8"))

    # 2) overwrite=False + probe_missing=True（解耦验证）：
    #    s2 完整跳过；s1 已存在但缺 bit_rate -> 触发探测并按字段补全，且保留 custom_tag！
    res_real = mediainfo_sync.sync_mediainfo_from_emby(
        db_session,
        overwrite=False,
        probe_missing=True,
        dry_run=False,
        rescan_health=False,
        strm_root_override=str(strm_root),
    )
    assert res_real["ok"] is True
    assert res_real["dry_run"] is False
    assert res_real["skipped_existing"] == 1
    assert res_real["incomplete_existing"] == 1
    assert res_real["probed_count"] == 1
    assert res_real["probed_success"] == 1
    assert res_real["written"] == 1
    assert res_real["merged"] == 1
    assert probe_calls == ["item_1"]

    merged_sc1 = json.loads(sc1.read_text(encoding="utf-8"))
    assert merged_sc1["bit_rate"] == 9800000
    assert merged_sc1["width"] == 1920
    assert merged_sc1["height"] == 1080
    assert merged_sc1["custom_tag"] == "keep_me"
    # s2 未被覆盖
    assert json.loads(sc2.read_text(encoding="utf-8"))["bit_rate"] == 12000000


def test_v23717_guangya_official_download_url_and_code254_message():
    """v2.37.17: 光鸭云盘直链使用官方 get_res_download_url + json={'fileId': fid}，并清晰透出非会员超大文件 code=254 提示。"""
    from app.extensions.adapters.guangya_adapter import GuangyaAdapter

    ad = GuangyaAdapter(cookie="", config={"access_token": "tok_gy_1"}, no_login=True)
    with (
        patch.object(ad, "_ensure_login", return_value=None),
        patch.object(
            ad._client,
            "_request_json",
            return_value={"code": 0, "msg": "success", "data": {"downloadUrl": "https://cdn.guangya.test/1.mkv", "fileSize": 102400}},
        ) as mock_req,
    ):
        info = ad.get_download_info_by_fid("fid_999")
    assert info["url"] == "https://cdn.guangya.test/1.mkv"
    assert info["size"] == 102400
    assert mock_req.call_args.args[0] == "POST"
    assert mock_req.call_args.args[1].endswith("/get_res_download_url")
    assert mock_req.call_args.kwargs == {"json": {"fileId": "fid_999"}}

    # 非会员大文件 code=254 透出明确中文原因，不再抛 json_body TypeError
    with (
        patch.object(ad, "_ensure_login", return_value=None),
        patch.object(
            ad._client,
            "_request_json",
            return_value={"code": 254, "msg": "网页端非会员下载文件大小超过限制，请开通会员或使用客户端下载"},
        ),
    ):
        with pytest.raises(RuntimeError, match="网页端非会员下载文件大小超过限制"):
            ad.get_download_info_by_fid("fid_big")


def test_v23718_login_background_douban_default_and_custom_validation(db_session, monkeypatch):
    """v2.37.18: 登录页全局背景默认豆瓣热门影视海报（经站内代理 + 缓存），支持自定义 URL 校验与纯色回退。"""
    import socket as _socket
    from app.core import net_safety as _net_safety
    from app.services import login_background as bg_svc

    _orig_getaddrinfo = _net_safety.socket.getaddrinfo

    def _mock_getaddrinfo(host, port, *a, **kw):
        if str(host or "").lower() == "cdn.example.com":
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]
        return _orig_getaddrinfo(host, port, *a, **kw)

    monkeypatch.setattr(_net_safety.socket, "getaddrinfo", _mock_getaddrinfo)
    bg_svc.clear_douban_background_cache()

    fake_douban = {
        "success": True,
        "data": {
            "items": [
                {
                    "title": "哪吒之魔童闹海",
                    "year": "2025",
                    "pic": {"normal": "https://img1.doubanio.com/view/photo/m_ratio_poster/public/p2916323291.jpg"},
                    "rating": {"value": 8.5},
                },
                {
                    "title": "星际穿越",
                    "year": "2014",
                    "pic": {"normal": "https://img9.doubanio.com/view/photo/m_ratio_poster/public/p2614988097.jpg"},
                    "rating": {"value": 9.4},
                },
            ]
        },
    }
    monkeypatch.setattr(bg_svc._douban_client, "get_list_data", lambda *a, **kw: fake_douban)
    monkeypatch.setattr(
        bg_svc,
        "_fetch_douban_hd_still",
        lambda _mt, sid: f"https://img3.doubanio.com/view/photo/l/public/still_{sid}.jpg" if sid else None,
    )

    # 1) 默认模式为 douban/movie_hot，默认 blur_px=0，无 id 时海报自动升级为 l_ratio_poster 并走站内代理
    pub = bg_svc.get_public_login_background(db_session)
    assert pub["mode"] == "douban"
    assert pub["douban_category"] == "movie_hot"
    assert pub["blur_px"] == 0
    assert len(pub["items"]) == 2
    assert pub["items"][0]["url"].startswith("/api/media/proxy-image?url=")
    assert "l_ratio_poster" in pub["items"][0]["url"]
    assert pub["items"][0]["title"] == "哪吒之魔童闹海"
    assert pub["items"][0]["rating"] == 8.5

    # 2) 非法自定义 URL（javascript: / loopback / 空列表）必须拦截
    with pytest.raises(ValueError):
        bg_svc.update_login_background_config(
            db_session,
            payload={"mode": "custom_url", "custom_urls": ["javascript:alert(1)"]},
        )
    with pytest.raises(ValueError):
        bg_svc.update_login_background_config(
            db_session,
            payload={"mode": "custom_url", "custom_urls": ["http://127.0.0.1/secret.jpg"]},
        )
    with pytest.raises(ValueError):
        bg_svc.update_login_background_config(
            db_session,
            payload={"mode": "custom_url", "custom_urls": []},
        )

    # 3) 合法自定义 URL（含外链与站内相对路径）保存生效
    saved = bg_svc.update_login_background_config(
        db_session,
        payload={
            "mode": "custom_url",
            "custom_urls": [
                "https://cdn.example.com/bg1.jpg",
                "/icon-512x512.png",
            ],
            "blur_px": 10,
            "overlay_opacity": 0.55,
            "rotate_seconds": 20,
        },
    )
    db_session.commit()
    assert saved["mode"] == "custom_url"
    assert len(saved["custom_urls"]) == 2
    assert saved["blur_px"] == 10
    assert saved["overlay_opacity"] == 0.55

    pub_custom = bg_svc.get_public_login_background(db_session)
    assert pub_custom["mode"] == "custom_url"
    assert [x["url"] for x in pub_custom["items"]] == [
        "https://cdn.example.com/bg1.jpg",
        "/icon-512x512.png",
    ]

    # 4) solid 模式返回空海报列表
    bg_svc.update_login_background_config(db_session, payload={"mode": "solid"})
    db_session.commit()
    pub_solid = bg_svc.get_public_login_background(db_session)
    assert pub_solid["mode"] == "solid"
    assert pub_solid["items"] == []


























