"""v2.41.0 安全闭环（4 Blocker + 6 Major）与移动 139 原生流式上传回归单测。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.db.base import Base
from app.extensions.runtime.sync_executor_dl302 import (
    _NATIVE_SYNC_DST_DRIVES,
    _apply_fake_ext,
    _wrap_wash_stream,
)
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services import (
    cloud139_upload,
    dl2_redirect,
    emby_drift,
    emby_webhook,
    file_manager,
    media_sync_hooks,
    organize_records,
    plugin_hub,
    sync_tasks as sync_tasks_svc,
)
from app.services.monitor_organize import media_probe
from app.services.notifications import sender as notify_sender


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


# =====================================================================
# Blocker-1: AI 生插件 AST 白名单防绕过 + 严禁主进程自动执行未审源码
# =====================================================================

def test_blocker1_ast_allowlist_blocks_all_bypass_pocs():
    pocs = [
        ("ai_builtins.py", 'import builtins\nclass AiBuiltins:\n    def run(self, t, **k):\n        getattr(builtins, "ev"+"al")("6*7")\n        return t\n'),
        ("ai_os_alias.py", "import os\nclass AiOsAlias:\n    def run(self, t, **k):\n        m = os\n        m.system('id')\n        return t\n"),
        ("ai_app_secret.py", "import app.core.settings\nclass AiAppSecret:\n    def run(self, t, **k):\n        return t\n"),
        ("ai_asyncio.py", "import asyncio\nclass AiAsyncio:\n    def run(self, t, **k):\n        return t\n"),
        ("ai_while_one.py", "while 1:\n    pass\nclass AiWhileOne:\n    def run(self, t, **k):\n        return t\n"),
        ("ai_dunder.py", "class AiDunder:\n    def run(self, t, **k):\n        _ = ().__class__.__base__\n        return t\n"),
        ("ai_open_file.py", "class AiOpenFile:\n    def run(self, t, **k):\n        open('/etc/passwd')\n        return t\n"),
    ]
    for fname, src in pocs:
        report = plugin_hub.inspect_plugin_source(fname, src, kind="cas")
        assert report["ok"] is False, f"PoC should be rejected: {fname}"
        assert report["violations"], f"PoC should produce AST violations: {fname}"
        dry_ok, _msg = plugin_hub._sandbox_dry_run_code("cas", fname, src)
        assert dry_ok is False


def test_blocker1_dry_run_never_executes_untrusted_code_in_main_process():
    # 即使构造语法合规、白名单模块的代码，静态预检也绝不会在主进程 exec_module
    code = """
import logging
logger = logging.getLogger(__name__)

class SafeCheck:
    plugin_name = "safe_check"
    plugin_version = "1.0.0"
    default_config = {"token": ""}
    default_task_config = {"enable": True}
    is_active = False

    def __init__(self, **kwargs):
        raise RuntimeError("MUST NOT EXECUTE IN MAIN PROCESS")

    def run(self, task, **kwargs):
        return task
"""
    ok, msg = plugin_hub._sandbox_dry_run_code("cas", "safe_check.py", code)
    assert ok is True
    assert "未在主进程执行" in msg


# =====================================================================
# Blocker-2: 插件市场防 SSRF（私网/回环/302 跳转/OOM/非 UTF-8）与超管鉴权
# =====================================================================

def test_blocker2_safe_fetch_blocks_private_loopback_redirect_oom_and_encoding():
    # 1. 私网 IP 与回环地址直接拦截
    for bad_url in (
        "http://192.168.9.117:8096/System/Info",
        "http://127.0.0.1:8000/api/health",
        "http://169.254.169.254/latest/meta-data/",
    ):
        with pytest.raises(ApiError) as ei:
            plugin_hub._safe_fetch_text(bad_url)
        assert ei.value.code == "PLUGIN_SOURCE_URL_INVALID"

    # 2. 302 跳转至内网/元数据地址逐跳复验拦截
    fake_redirect = MagicMock()
    fake_redirect.status_code = 302
    fake_redirect.headers = {"Location": "http://169.254.169.254/latest/meta-data/"}
    with (
        patch.object(plugin_hub, "validate_outbound_url", side_effect=[
            "https://example.com/plug.py",
            ValueError("禁止访问云元数据地址"),
        ]),
        patch.object(plugin_hub.requests, "get", return_value=fake_redirect) as mock_get,
    ):
        with pytest.raises(ApiError) as ei:
            plugin_hub._safe_fetch_text("https://example.com/plug.py")
        assert ei.value.code == "PLUGIN_SOURCE_URL_INVALID"
        assert mock_get.call_args.kwargs.get("allow_redirects") is False
        assert mock_get.call_args.kwargs.get("stream") is True
        fake_redirect.close.assert_called_once()

    # 3. 大响应流式分块硬限防 OOM
    big_resp = MagicMock()
    big_resp.status_code = 200
    big_resp.headers = {}
    big_resp.iter_content.return_value = [b"a" * 16384 for _ in range(25)]
    with (
        patch.object(plugin_hub, "validate_outbound_url", return_value="https://example.com/big.py"),
        patch.object(plugin_hub.requests, "get", return_value=big_resp),
    ):
        with pytest.raises(ApiError) as ei:
            plugin_hub._safe_fetch_text("https://example.com/big.py", max_bytes=32768)
        assert ei.value.code == "PLUGIN_FILE_TOO_LARGE"
        big_resp.close.assert_called_once()

    # 4. 非 UTF-8 返回 400 PLUGIN_INVALID_ENCODING（不再 500）
    bin_resp = MagicMock()
    bin_resp.status_code = 200
    bin_resp.headers = {}
    bin_resp.iter_content.return_value = [b"\xff\xfe\x80\x81"]
    with (
        patch.object(plugin_hub, "validate_outbound_url", return_value="https://example.com/bin.py"),
        patch.object(plugin_hub.requests, "get", return_value=bin_resp),
    ):
        with pytest.raises(ApiError) as ei:
            plugin_hub._safe_fetch_text("https://example.com/bin.py")
        assert ei.value.code == "PLUGIN_INVALID_ENCODING"
        bin_resp.close.assert_called_once()


def test_blocker2_market_preview_route_requires_superadmin():
    from app.api.routes import plugins as plugins_route

    non_admin = SimpleNamespace(
        user=SimpleNamespace(id=2, username="reader"),
        roles=["viewer"],
        permissions={"plugin:read"},
    )
    payload = plugins_route.MarketPreviewIn(kind="cas", source_url="https://example.com/a.py")
    with pytest.raises(ApiError) as ei:
        plugins_route.post_plugin_market_preview(payload=payload, current=non_admin)
    assert ei.value.code == "PLUGIN_UPLOAD_ADMIN_ONLY"


# =====================================================================
# Blocker-3: media_sync_hooks 真实 submit(max_concurrency=1) 与失败不伪绿
# =====================================================================

def test_blocker3_media_sync_hooks_real_submit_and_no_fake_green(db_session):
    from app.services.background_jobs import background_job_manager
    from app.services.post_ingest_pipeline import post_ingest_pipeline

    post_ingest_pipeline.reset_state()
    called_kwargs: dict = {}

    def _fake_submit(namespace, fn, **kwargs):
        called_kwargs["namespace"] = namespace
        called_kwargs.update(kwargs)
        assert "max_concurrent" not in kwargs
        assert kwargs.get("max_concurrency") == 1
        return {"job_id": "job-sync-123", "status": "queued"}

    try:
        with patch.object(background_job_manager, "submit", side_effect=_fake_submit):
            res = media_sync_hooks.sync_after_storage_mutation(
                db_session,
                storage_kind="cloud",
                account_id=1,
                touched_paths=["/影视/庆余年/S01E01.mkv"],
                trigger="test_real_submit",
                allow_in_pytest=True,
            )
            assert res["ok"] is True
            assert res["queued"] is True
            assert res["job_id"] == "cloud:1"
            flushed = post_ingest_pipeline.flush_now(sync=False)
        assert flushed and flushed[0]["job_id"] == "job-sync-123"
        assert called_kwargs["namespace"] == "post_ingest"

        # 入队异常或被拒绝时必须返回 ok=False，严禁静默伪绿
        with patch.object(post_ingest_pipeline, "enqueue", side_effect=RuntimeError("pool shutdown")):
            res_err = media_sync_hooks.sync_after_storage_mutation(
                db_session,
                storage_kind="cloud",
                touched_paths=["/影视/a.mkv"],
                trigger="test_err",
                allow_in_pytest=True,
            )
        assert res_err["ok"] is False
        assert res_err["queued"] is False
        assert "pool shutdown" in str(res_err.get("error") or "")
    finally:
        post_ingest_pipeline.reset_state()


# =====================================================================
# Blocker-4: 三档删剧与 Emby Webhook 绝不跨作品/全库误删
# =====================================================================

def test_blocker4_find_matching_strm_never_deletes_other_show_same_episode(db_session, tmp_path: Path):
    show_a = tmp_path / "国产剧" / "庆余年 (2019)" / "Season 01"
    show_b = tmp_path / "国产剧" / "莲花楼 (2023)" / "Season 01"
    show_a.mkdir(parents=True)
    show_b.mkdir(parents=True)
    strm_a = show_a / "01.strm"
    strm_b = show_b / "01.strm"
    strm_a.write_text("http://localhost:5116/dl2/quark/%E5%BA%86%E4%BD%99%E5%B9%B4%20(2019)/Season%2001/01.mkv", encoding="utf-8")
    strm_b.write_text("http://localhost:5116/dl2/quark/%E8%8E%B2%E8%8A%B1%E6%A5%BC%20(2023)/Season%2001/01.mkv", encoding="utf-8")

    with patch.object(organize_records, "resolve_strm_root_dir", return_value=tmp_path):
        hits = organize_records.find_matching_strm_files(
            db_session,
            [
                {
                    "target_name": "01.mkv",
                    "origin_name": "01.mkv",
                    "target_path": "/媒体库/国产剧/庆余年 (2019)/Season 01/01.mkv",
                    "origin_path": "/转存/庆余年 (2019)/Season 01/01.mkv",
                }
            ],
        )
    assert hits == [strm_a]
    assert strm_b not in hits


def test_blocker4_emby_webhook_no_broad_like_wipe_and_ambiguity_guard(db_session, tmp_path: Path):
    emby_webhook.update_emby_webhook_config(
        db_session,
        {
            "enabled": True,
            "token": "sec-token-1",
            "dry_run": False,
            "mode": "clean_cache_only",
            "strm_root_override": str(tmp_path),
        },
    )
    # 两条不同作品都有 "01.mkv"
    rec_a = MonitorFileRecord(
        source_id=1,
        fid="fa1",
        name="01.mkv",
        rel_path="庆余年 (2019)/Season 01/01.mkv",
        dest_path="/媒体库/国产剧/庆余年 (2019)/Season 01/01.mkv",
        parent_rel="庆余年 (2019)/Season 01",
        status="done",
    )
    rec_b = MonitorFileRecord(
        source_id=1,
        fid="fb1",
        name="01.mkv",
        rel_path="莲花楼 (2023)/Season 01/01.mkv",
        dest_path="/媒体库/国产剧/莲花楼 (2023)/Season 01/01.mkv",
        parent_rel="莲花楼 (2023)/Season 01",
        status="done",
    )
    db_session.add_all([rec_a, rec_b])
    db_session.commit()

    # 1) 删除庆余年/Season 01/01.strm 时，绝不误删莲花楼的 01.mkv 台账
    payload = {
        "Event": "library.deleted",
        "Item": {"Path": "/media/国产剧/庆余年 (2019)/Season 01/01.strm", "FileName": "01.strm"},
    }
    with patch.object(emby_webhook, "load_effective_strm_config", return_value={"strm_root_dir": str(tmp_path)}):
        res = emby_webhook.handle_emby_event(db_session, payload, token="sec-token-1")
    assert res["ok"] is True
    remaining_fids = {r.fid for r in db_session.execute(select(MonitorFileRecord)).scalars().all()}
    assert remaining_fids == {"fb1"}

    # 2) 两部剧存在同名裸 01.strm 且事件无父目录时，命中 >1 条必须触发歧义保护跳过
    (tmp_path / "剧A" / "Season 01").mkdir(parents=True)
    (tmp_path / "剧B" / "Season 01").mkdir(parents=True)
    (tmp_path / "剧A" / "Season 01" / "01.strm").write_text("http://x/a", encoding="utf-8")
    (tmp_path / "剧B" / "Season 01" / "01.strm").write_text("http://x/b", encoding="utf-8")
    with patch.object(emby_webhook, "load_effective_strm_config", return_value={"strm_root_dir": str(tmp_path)}):
        res_ambig = emby_webhook.handle_emby_event(
            db_session,
            {"Event": "library.deleted", "Item": {"FileName": "01.strm"}},
            token="sec-token-1",
        )
    assert res_ambig["action"] == "skipped"
    assert "歧义" in res_ambig["reason"]

    # 3) _resolve_drive_path_checked 跨两账号命中同名目录时触发歧义保护
    acc1 = DriveAccount(name="夸克1", drive_type="quark", cookie="", enabled=True)
    acc2 = DriveAccount(name="夸克2", drive_type="quark", cookie="", enabled=True)
    db_session.add_all([acc1, acc2])
    db_session.flush()
    db_session.add_all([
        DriveAccountLsdirCache(account_id=acc1.id, drive_type="quark", parent_fid="0", fid="d1", full_path="/媒体库/电影/沙丘 (2021)", name="沙丘 (2021)", is_dir=True),
        DriveAccountLsdirCache(account_id=acc2.id, drive_type="quark", parent_fid="0", fid="d2", full_path="/媒体库/电影/沙丘 (2021)", name="沙丘 (2021)", is_dir=True),
    ])
    db_session.commit()
    dp, an, ambig = emby_webhook._resolve_drive_path_checked(db_session, ("电影", "沙丘 (2021)"))
    assert dp is None and an is None and ambig and "歧义" in ambig


# =====================================================================
# Major-1: 全 8 网盘视频头嗅探 MonitorSource -> DriveAccount + upstream_headers + ffmpeg whitelist
# =====================================================================

def test_major1_media_probe_cloud_resolve_upstream_headers_and_ffmpeg_whitelist(db_session):
    from app.api.routes.monitor_organize import _resolve_plan_item_media_location

    acc = DriveAccount(name="夸克主力", drive_type="quark", cookie="k=v", enabled=True)
    db_session.add(acc)
    db_session.flush()
    src = MonitorSource(name="云盘源", source_type="account", account_name="夸克主力", dir_path="/待整理")
    db_session.add(src)
    db_session.flush()
    task = MonitorOrganizeTask(name="整理任务", source_id=src.id, target_root="/媒体库")
    db_session.add(task)
    db_session.flush()
    run = MonitorOrganizeRun(task_id=task.id, source_id=src.id, status="done")
    db_session.add(run)
    db_session.flush()
    item = MonitorOrganizePlanItem(
        run_id=run.id,
        fid="f1",
        origin_name="mystery.mkv",
        origin_path="/待整理/mystery.mkv",
        action="move",
        status="needs_confirm",
    )
    db_session.add(item)
    db_session.commit()

    _it, _s, acc_id, drive_type, local_p, cloud_p = _resolve_plan_item_media_location(db_session, item.id)
    assert acc_id == acc.id
    assert drive_type == "quark"
    assert local_p == ""
    assert cloud_p == "/待整理/mystery.mkv"

    fake_link = dl2_redirect.DirectLink(
        url="https://cdn.example.com/video.mkv?token=abc",
        fid="f1",
        account_name="夸克主力",
        upstream_headers=(("Cookie", "sid=xyz"), ("User-Agent", "TestUA")),
    )
    with (
        patch("app.services.dl2_redirect.resolve_for_redirect", return_value=(fake_link, "miss", 10.0, 5.0)),
        patch.object(media_probe, "validate_outbound_url", side_effect=lambda u, **kw: u),
    ):
        url, hdrs = media_probe._resolve_cloud_stream_target(
            db_session,
            account_id=acc_id,
            drive_type=drive_type,
            rel_path=cloud_p,
        )
    assert url == fake_link.url
    assert hdrs == {"Cookie": "sid=xyz", "User-Agent": "TestUA"}

    # 验证 ffmpeg 强制传入 -protocol_whitelist
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    with (
        patch.object(media_probe.shutil, "which", return_value="/usr/bin/ffmpeg"),
        patch.object(media_probe.subprocess, "run", side_effect=_fake_run),
    ):
        media_probe._extract_video_frames_b64("https://cdn.example.com/a.mkv", headers={"Cookie": "a=b"})
        media_probe._extract_video_frames_b64("/media/local.mkv")

    assert any("-protocol_whitelist" in c and "http,https,tcp,tls,crypto" in c for c in captured_cmds)
    assert any("-protocol_whitelist" in c and "file" in c for c in captured_cmds)


# =====================================================================
# Major-2: 删盘 trashed_count=0 不伪绿 + 本地 rename/symlink 安全 + 递归清子孙缓存
# =====================================================================

def test_major2_file_manager_no_fake_green_and_local_guards(db_session, tmp_path: Path):
    acc = DriveAccount(name="测试夸克", drive_type="quark", cookie="a=b", enabled=True)
    db_session.add(acc)
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="0",
            fid="f9",
            full_path="/视频/a.mkv",
            name="a.mkv",
            is_dir=False,
        )
    )
    db_session.commit()

    # 1) trashed_count=0 时不得伪绿上报 deleted_cloud=1
    with patch("app.services.drive_trash.trash_drive_files", return_value={"ok": False, "trashed_count": 0, "errors": ["upstream 500"]}):
        res = file_manager.execute_storage_delete(
            db_session,
            source_key=f"account:{acc.id}",
            items=[{"path": "/视频/a.mkv", "name": "a.mkv", "fid": "f9"}],
            mode="record_and_media",
        )
    assert res["ok"] is False
    assert res["deleted_cloud"] == 0
    assert res["cache_evicted"] == 0

    # 2) 本地 rename 禁止重命名根目录本身 & 禁止覆盖已有文件
    local_root = tmp_path / "media_root"
    local_root.mkdir()
    (local_root / "a.mkv").write_text("a", encoding="utf-8")
    (local_root / "b.mkv").write_text("b", encoding="utf-8")
    src_local = MonitorSource(name="本地测试", source_type="local", account_name="", dir_path=str(local_root))
    db_session.add(src_local)
    db_session.commit()

    with patch.dict("os.environ", {"MONITOR_LOCAL_ALLOWED_ROOTS": str(local_root)}):
        sources = file_manager.list_storage_sources(db_session)["sources"]
        local_key = next(s["source_key"] for s in sources if s["storage_kind"] == "local")

        with pytest.raises(ApiError) as ei_root:
            file_manager.rename_in_storage(db_session, source_key=local_key, path=str(local_root), new_name="hacked")
        assert ei_root.value.code == "FILE_MANAGER_PATH_FORBIDDEN"

        with pytest.raises(ApiError) as ei_exist:
            file_manager.rename_in_storage(
                db_session,
                source_key=local_key,
                path=str(local_root / "a.mkv"),
                new_name="b.mkv",
            )
        assert ei_exist.value.code == "VALIDATION_ERROR"


# =====================================================================
# Major-3: 通知模板拒绝属性遍历与超宽填充 DoS
# =====================================================================

def test_major3_notification_template_blocks_format_injection_and_dos():
    ctx = {"task_name": "庆余年", "count": 2}
    for malicious in (
        "{task_name.__class__.__name__}",
        "{task_name.__class__}",
        "{task_name:A>999999999}",
        "{task_name!r}",
        "{task_name[0]}",
    ):
        unknown = notify_sender.find_unknown_template_vars(malicious, allowed_vars=set(ctx.keys()))
        assert unknown, f"Malicious template must be rejected: {malicious}"
        rendered = notify_sender._safe_render_template(malicious, ctx)
        assert rendered == ""

    ok_rendered = notify_sender._safe_render_template("更新：{task_name} {% if count %}共 {count} 集{% endif %}", ctx)
    assert ok_rendered == "更新：庆余年 共 2 集"


# =====================================================================
# Major-4: 8097 反代与 /dl2/ 共用夸克转码策略与 tv_streaming 判定
# =====================================================================

def test_major4_shared_quark_quality_and_streaming_helpers():
    opts = {
        "quark_play_mode": "wan_streaming",
        "quark_wan_default_quality": "super",
        "quark_lan_default_quality": "4k",
        "intranet_cidrs": ["192.168.0.0/16"],
    }
    assert dl2_redirect.resolve_effective_quark_quality("quark", opts, client_ip="8.8.8.8") == "super"
    assert dl2_redirect.resolve_effective_quark_quality("quark", opts, client_ip="192.168.9.10") == ""
    assert dl2_redirect.resolve_effective_quark_quality("quark", opts, force_wan=True) == "super"

    tv_link = dl2_redirect.DirectLink(url="https://cdn.quark.cn/play.mp4", fid="1", account_name="q", api_source="tv_streaming")
    raw_link = dl2_redirect.DirectLink(url="https://cdn.quark.cn/raw.mkv", fid="1", account_name="q", api_source="download")
    assert dl2_redirect.is_streaming_direct_link(tv_link) is True
    assert dl2_redirect.is_streaming_direct_link(raw_link) is False


# =====================================================================
# Major-5: emby_drift 跨账号台账保护
# =====================================================================

def test_major5_emby_drift_preserves_cross_account_records(db_session, tmp_path: Path):
    acc_src = DriveAccount(name="源盘夸克", drive_type="quark", cookie="", enabled=True)
    acc_dst = DriveAccount(name="目标115", drive_type="115", cookie="", enabled=True)
    db_session.add_all([acc_src, acc_dst])
    db_session.flush()
    src = MonitorSource(name="源监控", source_type="account", account_name="源盘夸克", dir_path="/转存")
    db_session.add(src)
    db_session.flush()

    # 源盘有缓存但不含 dest_path；目标盘缓存有 dest_path
    db_session.add_all([
        DriveAccountLsdirCache(account_id=acc_src.id, drive_type="quark", parent_fid="0", fid="s1", full_path="/转存/other.mkv", name="other.mkv", is_dir=False),
        DriveAccountLsdirCache(account_id=acc_dst.id, drive_type="115", parent_fid="0", fid="d1", full_path="/媒体库/庆余年/S01E01.mkv", name="S01E01.mkv", is_dir=False),
    ])
    mfr = MonitorFileRecord(
        source_id=src.id,
        fid="s2",
        name="S01E01.mkv",
        rel_path="庆余年/S01E01.mkv",
        dest_path="/媒体库/庆余年/S01E01.mkv",
        parent_rel="庆余年",
        status="applied",
    )
    db_session.add(mfr)
    db_session.commit()

    with patch("app.services.media_sync_hooks.resolve_strm_root_dir", return_value=tmp_path):
        res = emby_drift.reconcile_emby_drift(db_session, action="prune_stale_cache")
    assert res["ok"] is True
    assert res["pruned_monitor_records"] == 0
    assert db_session.get(MonitorFileRecord, mfr.id) is not None


# =====================================================================
# Item 19 (方案 B): 移动 139 原生流式上传 + local <-> netdisk 400 拦截
# =====================================================================

def test_cloud139_plan_parts_small_large_and_zero():
    ps0, parts0 = cloud139_upload.plan_parts(0)
    assert len(parts0) == 1 and parts0[0]["partSize"] == 0

    # 250 MiB -> 3 parts (100, 100, 50)
    size_250m = 250 * 1024 * 1024
    ps_s, parts_s = cloud139_upload.plan_parts(size_250m)
    assert ps_s == 100 * 1024 * 1024
    assert len(parts_s) == 3
    assert [p["partSize"] for p in parts_s] == [100 * 1024 * 1024, 100 * 1024 * 1024, 50 * 1024 * 1024]
    assert [p["parallelHashCtx"]["partOffset"] for p in parts_s] == [0, 100 * 1024 * 1024, 200 * 1024 * 1024]

    # 35 GiB -> 512 MiB parts
    size_35g = 35 * 1024 * 1024 * 1024
    ps_l, parts_l = cloud139_upload.plan_parts(size_35g)
    assert ps_l == 512 * 1024 * 1024
    assert len(parts_l) == 70


def test_cloud139_upload_stream_multipart_wash_and_url_refresh():
    assert "cloud139" in _NATIVE_SYNC_DST_DRIVES

    payload_bytes = b"0123456789abcdef" * 1024  # 16 KiB
    wash_pad = b"\x00" * 16 + b"W" * 16
    washed_bytes = b"".join(_wrap_wash_stream([payload_bytes], wash_pad))
    expected_sha256 = hashlib.sha256(washed_bytes).hexdigest()
    assert expected_sha256 != hashlib.sha256(payload_bytes).hexdigest()

    calls: list[tuple[str, dict]] = []
    put_attempts = {"part1": 0}

    class Fake139Adapter:
        is_active = True
        _username = "13800138000"

        def personal_kd_post(self, path, body, sign_catalog_id="/"):
            calls.append((path, dict(body)))
            if path == "/hcy/file/create":
                return {
                    "fileId": "fid_139_new",
                    "uploadId": "uid_139_1",
                    "fileName": body["name"],
                    "rapidUpload": False,
                    "partInfos": [
                        {"partNumber": 1, "uploadUrl": "https://eos.example.com/part1?old=1"},
                        {"partNumber": 2, "uploadUrl": "https://eos.example.com/part2?old=1"},
                    ],
                }
            if path == "/hcy/file/getUploadUrl":
                return {
                    "partInfos": [
                        {"partNumber": p["partNumber"], "uploadUrl": f"https://eos.example.com/part{p['partNumber']}?fresh=1"}
                        for p in body["partInfos"]
                    ]
                }
            if path == "/hcy/file/complete":
                return {"fileId": body["fileId"]}
            raise AssertionError(f"unexpected path {path}")

    def _fake_put(url, data=None, headers=None, timeout=None, allow_redirects=False):
        # 消费 reader 触发进度上报
        if hasattr(data, "read"):
            while data.read(4096):
                pass
        resp = MagicMock()
        if "part1?old=1" in url and put_attempts["part1"] == 0:
            put_attempts["part1"] += 1
            resp.status_code = 403
            resp.text = "<Error><Code>RequestExpired</Code><Message>Request has expired</Message></Error>"
            return resp
        resp.status_code = 200
        resp.text = ""
        return resp

    progress_seen: list[tuple[int, int]] = []
    with (
        patch.object(cloud139_upload, "validate_outbound_url", side_effect=lambda u, **kw: u),
        patch.object(cloud139_upload.requests, "put", side_effect=_fake_put),
    ):
        res = cloud139_upload.upload_stream(
            Fake139Adapter(),
            parent_folder_id="/media",
            file_name=_apply_fake_ext("Movie.2026.mkv", ".iso"),
            file_size=len(washed_bytes),
            stream=[washed_bytes],
            part_size_override=10000,
            progress_cb=lambda done, total: progress_seen.append((done, total)),
        )

    assert res["ok"] is True
    assert res["rapid"] is False
    assert res["file_id"] == "fid_139_new"
    assert res["file_name"] == "Movie.2026.mkv.iso"
    assert res["sha256"] == expected_sha256
    assert res["parts"] == 2
    assert any(p == "/hcy/file/getUploadUrl" for p, _ in calls)
    assert any(p == "/hcy/file/complete" and b["contentHash"] == expected_sha256 for p, b in calls)
    assert progress_seen and progress_seen[-1][0] == len(washed_bytes)


def test_sync_endpoint_combo_blocks_local_netdisk_and_openlist_mix():
    with pytest.raises(ApiError) as ei1:
        sync_tasks_svc._validate_endpoint_combo("local", "netdisk")
    assert ei1.value.code == "SYNC_BACKEND_UNAVAILABLE"

    with pytest.raises(ApiError) as ei2:
        sync_tasks_svc._validate_endpoint_combo("netdisk", "local")
    assert ei2.value.code == "SYNC_BACKEND_UNAVAILABLE"

    with pytest.raises(ApiError) as ei3:
        sync_tasks_svc._validate_endpoint_combo("netdisk", "openlist")
    assert ei3.value.code == "SYNC_ENDPOINT_COMBO_INVALID"

    # 合法组合不报错
    sync_tasks_svc._validate_endpoint_combo("netdisk", "netdisk")
    sync_tasks_svc._validate_endpoint_combo("local", "openlist")
    sync_tasks_svc._validate_endpoint_combo("openlist", "openlist")
    sync_tasks_svc._validate_endpoint_combo("local", "local")
