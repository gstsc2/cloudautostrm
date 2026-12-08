"""v2.46.1 回归测试：PB 级大盘分网盘扫盘引擎、DriveOp 运行时中间件、差量 STRM 落盘与 302 双进程物理隔离。"""

from __future__ import annotations

from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import DRIVE_ACCOUNT_READ, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.runtime.drive_op import (
    DriveErrorKind,
    DriveSingleFlight,
    PRIORITY_BACKGROUND,
    PRIORITY_PLAYBACK,
    PlaybackProbeShield,
    PriorityDrivePacer,
    account_health_gatekeeper,
    classify_drive_error,
    is_115_risk_dir_name,
    is_media_scanner_probe_ua,
    parse_retry_after,
)
from app.main import app, create_app
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl2_redirect, dl302_strm
from app.services.drive_account_lsdir_cache import (
    _list_drive_account_lsdir_direct_children_by_path,
    upsert_drive_account_lsdir_items,
)
from app.services.drive_account_lsdir_scan import TargetPathSpec, _refresh_account_paths, scan_is_complete
from app.services.lsdir_engine.profiles import (
    get_drive_scan_profile,
    list_drive_scan_profiles,
    resolve_effective_scan_settings,
)


def test_v2461_strm_long_utf8_filename_truncation_and_diff_manifest(tmp_path: Path):
    """验证超长日文文件名（>255 UTF-8 字节）确定性截断不炸 Errno 36，.strm 内部仍保留完整直链，且二次重建走哈希快路径。"""
    strm_root = tmp_path / "strm_out"
    long_jp_stem = (
        "バーレスク東京 アルカホール まいかちゃん　ゆかちゃん　ラムちゃん　さえちゃん "
        "りのさん カズキさん ぱんなさん みのりさん うららちゃん のあさん MCクロトさん ICHIGOさん "
        "完全保存版高画質ライブ映像"
    )
    assert len(f"{long_jp_stem}.strm".encode("utf-8")) > 255
    rel_long = f"115480/视频/{long_jp_stem}.strm"
    full_url = f"http://127.0.0.1:5115/dl2/115/115480/%E8%A7%86%E9%A2%91/{long_jp_stem}.mp4"
    rel_normal = "115480/视频/normal.strm"
    normal_url = "http://127.0.0.1:5115/dl2/115/115480/normal.mp4"

    res1 = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="auto",
        tree={rel_long: full_url, rel_normal: normal_url},
        prune_orphans=True,
    )
    assert res1["added_files"] == 2
    assert res1["skipped_os_errors"] == 0

    written = list((strm_root / "115480" / "视频").glob("*.strm"))
    assert len(written) == 2
    for p in written:
        assert len(p.name.encode("utf-8")) <= 255
    # 截断后的 .strm 内容必须仍是完整未截断直链 URL
    long_written = [p for p in written if p.name != "normal.strm"][0]
    assert long_written.read_text(encoding="utf-8") == full_url

    # 二次重建命中哈希快照：跳过 read_text 仍准确判 unchanged
    res2 = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="auto",
        tree={rel_long: full_url, rel_normal: normal_url},
        prune_orphans=True,
    )
    assert res2["unchanged_files"] == 2
    assert res2["added_files"] == 0
    assert res2["updated_files"] == 0

    # 手删磁盘文件后，stat 检查能自动自愈补写
    (strm_root / "115480" / "视频" / "normal.strm").unlink()
    res3 = dl302_strm._write_strm_files(
        root_dir=str(strm_root),
        mode="auto",
        tree={rel_long: full_url, rel_normal: normal_url},
        prune_orphans=True,
    )
    assert res3["added_files"] == 1
    assert res3["unchanged_files"] == 1
    assert (strm_root / "115480" / "视频" / "normal.strm").is_file()


def test_v2461_drive_op_pacer_errors_singleflight_and_probe_shield():
    """验证 DriveOp 结构化错误分类、Retry-After、AIMD Pacer、SingleFlight 合并与 ffprobe 护盾。"""
    assert parse_retry_after("45") == 45.0
    assert parse_retry_after("invalid") is None
    assert is_115_risk_dir_name("**") is True
    assert is_115_risk_dir_name("正常目录") is False

    assert classify_drive_error("HTTP 429 Too Many Requests", status_code=429, retry_after="12").kind == DriveErrorKind.RATE_LIMIT
    assert classify_drive_error("ExceedMaxConcurrency").kind == DriveErrorKind.RATE_LIMIT
    assert classify_drive_error("账号触发安全验证风控").kind == DriveErrorKind.RISK_CONTROL
    assert classify_drive_error("cookie已失效请重新登录", status_code=401).kind == DriveErrorKind.AUTH
    assert classify_drive_error("folder_not_found", status_code=404).kind == DriveErrorKind.NOT_FOUND

    # AIMD 降速与恢复 + 播放高优车道不阻塞
    pacer = PriorityDrivePacer(base_rps=2.0, min_rps=0.2, max_rps=4.0, jitter_ratio=0.0)
    assert pacer.acquire(priority=PRIORITY_PLAYBACK, min_interval_override=0.02) is True
    reduced = pacer.record_rate_limit(retry_after=0.05, cooldown_floor=0.05)
    assert reduced == 1.0
    for _ in range(10):
        pacer.record_success()
    assert pacer.current_rps > 1.0

    # SingleFlight 并发收敛：5 线程并发只触发 1 次上游
    sf = DriveSingleFlight()
    call_count = 0
    lock = threading.Lock()

    def _expensive():
        nonlocal call_count
        time.sleep(0.05)
        with lock:
            call_count += 1
        return "ok-payload"

    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(sf.do("k1", _expensive))) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert call_count == 1
    assert results == ["ok-payload"] * 5

    # ffprobe 护盾：仅拦探测 UA，不拦 Infuse/VidHub/浏览器
    assert is_media_scanner_probe_ua("Lavf/60.3.100") is True
    assert is_media_scanner_probe_ua("EmbyServer/4.8.10") is True
    assert is_media_scanner_probe_ua("Infuse-Direct/7.8") is False
    assert is_media_scanner_probe_ua("VidHub/1.6 CFNetwork") is False
    shield = PlaybackProbeShield(max_concurrent_per_drive=2, probe_rps=50.0)
    with shield.guard_if_probe(drive_key="115", user_agent="Infuse-Direct/7.8") as guarded:
        assert guarded is False
    with shield.guard_if_probe(drive_key="115", user_agent="Lavf/60.3.100") as guarded:
        assert guarded is True
    assert shield.stats()["throttled_probe_requests"] == 1


def test_v2461_per_drive_profiles_and_account_overrides():
    """验证 8 大网盘独立 Profile 与单账号安全夹紧覆写。"""
    profiles = list_drive_scan_profiles()
    assert profiles["115"]["default_concurrency"] == 1
    assert profiles["115"]["default_rps"] == 1.0
    assert profiles["cloud189"]["default_concurrency"] == 3
    assert profiles["cloud189"]["default_rps"] == 3.0
    assert profiles["123pan"]["default_concurrency"] == 2
    assert profiles["quark"]["default_concurrency"] == 1
    assert profiles["aliyun"]["default_concurrency"] == 1
    assert get_drive_scan_profile("189").drive_type == "cloud189"

    # 账号级覆写必须夹紧到本盘安全上下限内
    eff = resolve_effective_scan_settings("quark", {"scan_rps": 99.0, "scan_concurrency": 99})
    assert eff.rps == profiles["quark"]["max_rps"]
    assert eff.concurrency == profiles["quark"]["max_concurrency"]


def test_v2461_lsdir_cache_pick_code_rename_preserve_and_chunked_in(db_session):
    """验证 lsdir_cache 持久化 pick_code/content_hash、目录改名前缀保留后代、根目录精准直系查询与大目录分片查询。"""
    acc = DriveAccount(
        name="115_v2461",
        drive_type="115",
        cookie="UID=1; CID=2; SEID=3",
        config_json="{}",
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    # 1) 写入根目录与子目录及文件（含 pickcode & sha1）
    upsert_drive_account_lsdir_items(
        db_session,
        account_id=acc.id,
        drive_type="115",
        parent_fid="0",
        parent_path="/",
        items=[{"fid": "d1", "file_name": "电影", "dir": True}],
    )
    upsert_drive_account_lsdir_items(
        db_session,
        account_id=acc.id,
        drive_type="115",
        parent_fid="d1",
        parent_path="/电影",
        items=[
            {
                "fid": "f100",
                "file_name": "测试.mkv",
                "dir": False,
                "size": 1024,
                "pickcode": "pc_fast_001",
                "sha1": "deadbeef1234",
            }
        ],
    )
    db_session.commit()

    # 验证根目录直系查询仅返回 /电影（不含后代 /电影/测试.mkv）
    root_children = _list_drive_account_lsdir_direct_children_by_path(db_session, account_id=acc.id, parent_path="/")
    assert [r.full_path for r in root_children] == ["/电影"]

    # 验证 /dl2/115 缓存查询能拿到 pick_code
    fid, is_dir, size, pc = dl2_redirect._lookup_cached_meta_full(db_session, acc.id, ["/电影/测试.mkv"])
    assert (fid, is_dir, size, pc) == ("f100", False, 1024, "pc_fast_001")

    # 2) 目录改名 /电影 -> /Movies 后，后代 /Movies/测试.mkv 保留不丢失
    upsert_drive_account_lsdir_items(
        db_session,
        account_id=acc.id,
        drive_type="115",
        parent_fid="0",
        parent_path="/",
        items=[{"fid": "d1", "file_name": "Movies", "dir": True}],
    )
    db_session.commit()
    migrated = (
        db_session.query(DriveAccountLsdirCache)
        .filter(DriveAccountLsdirCache.account_id == acc.id, DriveAccountLsdirCache.fid == "f100")
        .first()
    )
    assert migrated is not None
    assert migrated.full_path == "/Movies/测试.mkv"
    assert migrated.pick_code == "pc_fast_001"

    # 3) 超 400 文件分片 upsert 不触发 SQLite 变量上限
    bulk_items = [{"fid": f"bf_{i}", "file_name": f"ep_{i:04d}.mp4", "dir": False, "size": i} for i in range(450)]
    upsert_drive_account_lsdir_items(
        db_session,
        account_id=acc.id,
        drive_type="115",
        parent_fid="d1",
        parent_path="/Movies",
        items=bulk_items,
    )
    db_session.commit()
    assert (
        db_session.query(DriveAccountLsdirCache)
        .filter(DriveAccountLsdirCache.account_id == acc.id)
        .count()
        >= 450
    )


def test_v2461_115_risk_dir_guard_and_convert_numeric_ts(db_session, monkeypatch):
    """验证 115 `**` 风控目录自动跳过并锁死 scan_is_complete=False，且 _convert_dir_item 兼容整型时间戳。"""
    c115 = Cloud115Adapter(cookie="UID=1; CID=2; SEID=3", no_login=True)
    conv = c115._convert_dir_item({"fid": "999", "n": "demo.mkv", "s": 2048, "t": 1733000000, "pc": "pc9", "sha": "abc"})
    assert conv["pickcode"] == "pc9"
    assert conv["sha1"] == "abc"
    assert conv["updated_at"] == 1733000000 * 1000

    acc = DriveAccount(
        name="115_risk_acc",
        drive_type="115",
        cookie="UID=1; CID=2; SEID=3",
        config_json="{}",
        enabled=True,
        runtime_status="active",
    )
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    fake_adapter = MagicMock()
    fake_adapter.config = {}
    fake_adapter.account_name = acc.name
    fake_adapter._rate_limit_key = f"115:test:{acc.id}"
    fake_adapter.get_fids.return_value = [{"file_path": "/video", "fid": "root_v"}]
    fake_adapter.ls_dir.return_value = {
        "code": 0,
        "data": {
            "list": [
                {"fid": "risk_1", "file_name": "**", "dir": True},
                {"fid": "ok_1", "file_name": "good.mkv", "dir": False, "size": 100, "pickcode": "pc_ok"},
            ]
        },
    }
    monkeypatch.setenv("XXM_TESTING", "1")
    account_health_gatekeeper.reset()

    stats = _refresh_account_paths(
        account_id=acc.id,
        drive_type="115",
        adapter=fake_adapter,
        target_paths=[TargetPathSpec(full_path="/video", recursive=True)],
        lsdir_scope={"cache_base_path": "/video"},
    )
    assert stats.failed_dirs >= 1
    assert scan_is_complete(stats) is False
    # 不得递归进入 ** 风控目录
    assert fake_adapter.ls_dir.call_count == 1
    assert account_health_gatekeeper.get_cooldown_remaining(fake_adapter._rate_limit_key) > 0
    account_health_gatekeeper.reset()


def test_v2461_cloud189_pagination_uses_real_merged_count(monkeypatch):
    """验证天翼云盘 ls_dir 服务端截断 pageSize 时按真实 len(merged) >= count 翻完所有页，绝不提前截断。"""
    adapter = Cloud189Adapter(cookie="SSON=abc", no_login=True)
    monkeypatch.setattr(adapter, "_ensure_login", lambda: None)

    pages = {
        1: {"fileListAO": {"count": 4, "folderList": [], "fileList": [{"id": "1", "name": "a.mp4", "size": 10}, {"id": "2", "name": "b.mp4", "size": 10}]}},
        2: {"fileListAO": {"count": 4, "folderList": [], "fileList": [{"id": "3", "name": "c.mp4", "size": 10}, {"id": "4", "name": "d.mp4", "size": 10}]}},
    }
    calls = []

    def _fake_req(method, url, params=None, timeout=15):
        calls.append(dict(params or {}))
        return pages.get(int((params or {}).get("pageNum", 1)), {"fileListAO": {"count": 4, "folderList": [], "fileList": []}})

    monkeypatch.setattr(adapter, "_request_json", _fake_req)
    res = adapter.ls_dir("folder_1")
    assert res["code"] == 0
    assert len(res["data"]["list"]) == 4
    assert len(calls) == 2


def test_v2461_playback_role_app_isolation_and_internal_sync(db_session):
    """验证独立播放面应用仅挂载健康/播放/WebDAV 路由，不挂载控制面管理路由，且回环同步/探活正常。"""
    pb_app = create_app(app_role="playback")
    route_paths = {getattr(r, "path", "") for r in pb_app.routes}
    assert "/api/health" in route_paths
    assert "/api/dl2/internal/health" in route_paths
    assert "/api/dl2/internal/sync" in route_paths
    assert "/dl2/{drive}/{path:path}" in route_paths
    assert "/api/tasks" not in route_paths
    assert "/api/drive-accounts" not in route_paths

    client = TestClient(pb_app)
    r_health = client.get("/api/dl2/internal/health")
    assert r_health.status_code == 200
    assert r_health.json()["role"] == "playback"

    r_sync = client.post("/api/dl2/internal/sync", json={"clear_dl2_cache": True})
    assert r_sync.status_code == 200
    assert r_sync.json()["ok"] is True

    # 验证控制面 /api/drive-accounts/scan-profiles 可正常返回 10 盘配置
    cur = CurrentUser(
        user=SimpleNamespace(id=1, username="admin_v2461", is_active=True),
        roles=["admin"],
        permissions={DRIVE_ACCOUNT_READ, TASK_READ, TASK_WRITE},
    )
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = lambda: cur
    try:
        ctrl_client = TestClient(app)
        rp = ctrl_client.get("/api/drive-accounts/scan-profiles")
        assert rp.status_code == 200
        assert "115" in rp.json()["profiles"]
        assert "cloud189" in rp.json()["profiles"]
    finally:
        app.dependency_overrides.clear()
