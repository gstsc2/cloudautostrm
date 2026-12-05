"""Batch P0 全局审计专项回归测试（P0-1 ~ P0-6）：
- P0-1 (B-01): strm_root_dir 提权阻断（/app/backend/data 等）+ preview 禁止读取 secrets.json + WebDAV/hooks 二次校验
- P0-2 (B-05/B-06): reconcile_orphan_strm_files & run_strm_sync 跨账号/残缺缓存防误删 + sidecar 进回收站不硬删
- P0-3 (B-08): library_delete 单集删除不误删 tvshow.nfo/poster.jpg/.dl302_strm_manifest_* + 路径段匹配不误中 沙丘2
- P0-4 (B-09): monitor_organize/applier replace 同目录同名不自毁 + 移动失败恢复旧目标不双失
- P0-5 (B-07/B-10): native_cas fast_compute_only 写 last_error 不报缺列 + ai_agent 审批原子 CAS 防并发双执行 + tool 异常回滚
- P0-6 (M-01~M-07): IPv4-mapped IPv6/CGNAT/尾随点/DNS Fail-Closed、出网/反代/有界读取、插件仅 admin + AST 加固、
                    跨源改 URL 禁继承旧密钥、飞牛 extra_config 脱敏与备份清洗、声明式导入白名单/校验、
                    setup_token 反代头防绕过与按用户名维度的登录/WebDAV 限流。
"""

from __future__ import annotations

import base64
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.net_safety import (
    safe_read_bounded_response,
    validate_outbound_url,
    validate_strm_root_path,
)
from app.core.permissions import PLUGIN_WRITE, ROLE_WRITE
from app.core.settings import settings
from app.db.base import Base
from app.models.ai_agent import AgentActionApproval, AgentSession
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.models.system_config import SystemConfig
from app.models.user import User
from app.schemas.media_post import MediaTargetUpdateIn
from app.services import (
    backup_restore,
    custom_plugins,
    dl302_settings,
    dl302_strm,
    library_delete,
    media_sync_hooks,
    native_cas,
    plugins as plugins_service,
    resource_search,
    sync_plugins as sync_plugins_service,
    webdav_accounts,
    webdav_service,
    wecom_agent,
)
from app.services.ai_agent import config as ai_agent_config
from app.services.ai_agent import runtime as ai_agent_runtime
from app.services.ai_agent import tools as ai_agent_tools
from app.services.dl302_strm_parts import preview as strm_preview
from app.services.monitor_organize import ai_provider, applier
from app.services.notifications import settings as notif_settings
from app.api.routes import auth as auth_route
from app.api.routes import media_targets as media_targets_route
from app.api.routes import setup as setup_route


# =============================================================================
# P0-1 (B-01): strm_root_dir 提权阻断与 secrets.json 预览拦截
# =============================================================================


def test_p0_1_strm_root_dir_blocks_app_data_and_system_dirs():
    app_data = Path(settings.resolved_app_data_dir).resolve()
    forbidden_paths = [
        "/app/backend/data",
        "/app/backend",
        "/app",
        "/",
        "/etc",
        str(app_data),
        str(app_data.parent),
        str(app_data / "sub"),
    ]
    for bad in forbidden_paths:
        with pytest.raises(ValueError):
            validate_strm_root_path(bad)
        with pytest.raises(ApiError) as exc_info:
            dl302_settings.validate_strm_root_dir(bad)
        assert exc_info.value.http_status == 400

    assert dl302_settings.validate_strm_root_dir("/strm") == "/strm"


def _set_strm_config_for_test(db_session, *, strm_root_dir: str, extra: dict | None = None) -> None:
    payload = {"strm_enabled": True, "strm_layout": "flat", "strm_prefix_url": "http://127.0.0.1:5116"}
    if extra:
        payload.update(extra)
    dl302_settings.update_dl302_setting(db_session, payload=payload)
    row = dl302_settings.get_or_create_dl302_setting(db_session)
    kv = dl302_settings.parse_dl302_config_kv(row.config_kv)
    kv[dl302_settings.DL302_STRM_ROOT_DIR_KEY] = strm_root_dir
    row.config_kv = dl302_settings.serialize_dl302_config_kv(kv)
    db_session.commit()


def test_p0_1_preview_and_webdav_reject_app_data_and_generic_json(db_session, tmp_path):
    # 1. 合法临时目录下：禁止预览 secrets.json / config.json，允许 .strm / .nfo / -mediainfo.json
    _set_strm_config_for_test(db_session, strm_root_dir=str(tmp_path))

    (tmp_path / "secrets.json").write_text('{"jwt_secret":"topsecret"}', encoding="utf-8")
    (tmp_path / "config.json").write_text('{"k":"v"}', encoding="utf-8")
    (tmp_path / "movie.strm").write_text("http://127.0.0.1:5116/dl2/quark/movie.mkv", encoding="utf-8")
    (tmp_path / "movie.nfo").write_text("<movie><title>Test</title></movie>", encoding="utf-8")
    (tmp_path / "movie-mediainfo.json").write_text('{"streams":[]}', encoding="utf-8")

    for bad_name in ("secrets.json", "config.json"):
        with pytest.raises(ApiError) as exc_info:
            strm_preview.preview_strm_file(db_session, rel_path=bad_name)
        assert exc_info.value.http_status == 400
        assert exc_info.value.code == "STRM_PREVIEW_UNSUPPORTED_FILE"

    for ok_name in ("movie.strm", "movie.nfo", "movie-mediainfo.json"):
        res = strm_preview.preview_strm_file(db_session, rel_path=ok_name)
        assert res["name"] == ok_name
        assert res["content"]

    # 2. 若 DB 中 strm_root_dir 被直接篡改为 app_data_dir，preview / WebDAV / media_sync_hooks 二次防线一律拒绝
    app_data = Path(settings.resolved_app_data_dir).resolve()
    _set_strm_config_for_test(db_session, strm_root_dir=str(app_data))

    with pytest.raises(ApiError) as exc_info:
        strm_preview.preview_strm_file(db_session, rel_path="movie.strm")
    assert exc_info.value.http_status in (400, 403)

    assert webdav_service.resolve_strm_root_dir(db_session) is None
    assert media_sync_hooks.resolve_strm_root_dir(db_session) == Path("/strm")


# =============================================================================
# P0-2 (B-05 & B-06): STRM 孤儿对账与全量同步跨账号防误删护栏
# =============================================================================


def test_p0_2_reconcile_aborts_on_unsafe_account_and_trashes_sidecars(db_session, tmp_path, monkeypatch):
    _set_strm_config_for_test(
        db_session,
        strm_root_dir=str(tmp_path),
        extra={"strm_mode": "independent", "strm_layout": "flat", "dl2_strm_drives": ["cloud189", "115"]},
    )

    acc_ok = DriveAccount(
        name="正常天翼",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=demo_ok",
        config_json=json.dumps({"cookies": "COOKIE_LOGIN_USER=demo_ok", "strm_scan_path": "/媒体库"}),
        enabled=True,
        runtime_status="active",
    )
    acc_bad = DriveAccount(
        name="失活115",
        drive_type="115",
        cookie="UID=123_A1_1; CID=abc; SEID=def",
        config_json=json.dumps({"cookies": "UID=123_A1_1; CID=abc; SEID=def", "strm_scan_path": "/媒体库"}),
        enabled=True,
        runtime_status="auth_error",
    )
    db_session.add_all([acc_ok, acc_bad])
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_ok.id,
            drive_type="cloud189",
            fid="f_keep",
            parent_fid="0",
            name="keep.mkv",
            is_dir=False,
            size=1024,
            full_path="/媒体库/Keep/keep.mkv",
        )
    )
    db_session.commit()

    # 先通过真实 run_strm_sync 生成受保护的合法 .strm
    sync_res = dl302_strm.run_strm_sync(db_session, mode="full", refresh_first=False, prune_orphans=False)
    assert sync_res["ok"] is True
    generated_strms = [p for p in tmp_path.rglob("*.strm") if ".trash" not in p.parts]
    assert len(generated_strms) == 1
    keep_strm = generated_strms[0]

    orphan_dir = tmp_path / "OrphanShow"
    orphan_dir.mkdir(parents=True)
    orphan_strm = orphan_dir / "ep1.strm"
    orphan_nfo = orphan_dir / "tvshow.nfo"
    orphan_strm.write_text("http://127.0.0.1/dl2/quark/old.mkv", encoding="utf-8")
    orphan_nfo.write_text("<tvshow><title>Orphan</title></tvshow>", encoding="utf-8")

    # 存在失活账号时，dry_run=False 必须中止并保留全部文件
    res_abort = dl302_strm.reconcile_orphan_strm_files(db_session, dry_run=False)
    assert res_abort["ok"] is False
    assert res_abort["reason"] == "unsafe_partial_cache"
    assert res_abort["unsafe_accounts"]
    assert orphan_strm.exists()
    assert orphan_nfo.exists()

    # 停用异常账号并模拟正常账号扫描完成：孤儿 .strm 与 tvshow.nfo 应移入 .trash 而不硬删
    acc_bad.enabled = False
    db_session.commit()
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.scan_is_complete",
        lambda **_kw: True,
    )
    res_ok = dl302_strm.reconcile_orphan_strm_files(db_session, dry_run=False)
    assert res_ok["ok"] is True
    assert keep_strm.exists()
    assert not orphan_strm.exists()
    assert not orphan_nfo.exists()
    trashed_nfos = list((tmp_path / ".trash").rglob("tvshow.nfo"))
    trashed_strms = list((tmp_path / ".trash").rglob("ep1.strm"))
    assert len(trashed_nfos) == 1
    assert len(trashed_strms) == 1


def test_p0_2_full_sync_downgrades_prune_when_any_account_unsafe_or_empty(db_session, tmp_path, monkeypatch):
    _set_strm_config_for_test(
        db_session,
        strm_root_dir=str(tmp_path),
        extra={"strm_mode": "independent", "strm_layout": "flat", "dl2_strm_drives": ["cloud189", "115"]},
    )

    acc_ok = DriveAccount(
        name="活跃天翼",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=demo_ok",
        config_json=json.dumps({"cookies": "COOKIE_LOGIN_USER=demo_ok", "strm_scan_path": "/媒体库"}),
        enabled=True,
        runtime_status="active",
    )
    acc_empty = DriveAccount(
        name="空缓存115",
        drive_type="115",
        cookie="UID=123_A1_1; CID=abc; SEID=def",
        config_json=json.dumps({"cookies": "UID=123_A1_1; CID=abc; SEID=def", "strm_scan_path": "/媒体库"}),
        enabled=True,
        runtime_status="active",
    )
    db_session.add_all([acc_ok, acc_empty])
    db_session.flush()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_ok.id,
            drive_type="cloud189",
            fid="f_1",
            parent_fid="0",
            name="movie.mkv",
            is_dir=False,
            size=2048,
            full_path="/媒体库/Movie/movie.mkv",
        )
    )
    db_session.commit()

    # 预先放入“本属于另一网盘”的存量 .strm
    existing_other = tmp_path / "From115" / "show.strm"
    existing_other.parent.mkdir(parents=True)
    existing_other.write_text("http://127.0.0.1/dl2/115/show.mkv", encoding="utf-8")

    # 模拟前置刷新完成但 115 账号缓存为空：必须触发 P0-2 的 unsafe_or_empty_accounts 降级，严禁删除存量 .strm
    monkeypatch.setattr(
        "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
        lambda *a, **kw: {"ok": True, "scanned_files": 0, "errors": []},
    )
    res = dl302_strm.run_strm_sync(db_session, mode="full", refresh_first=True, prune_orphans=True)
    assert res["ok"] is True
    assert res["prune_downgraded_reason"] == "unsafe_or_empty_accounts"
    assert existing_other.exists(), "存在空缓存/异常账号时 full 同步严禁删除存量 .strm"


# =============================================================================
# P0-3 (B-08): library_delete 单集防误删父剧/manifest 与路径段精确匹配
# =============================================================================


def test_p0_3_episode_delete_preserves_tvshow_nfo_manifest_and_other_works(tmp_path):
    manifest = tmp_path / ".dl302_strm_manifest_auto.json"
    manifest.write_text("{}", encoding="utf-8")

    show1 = tmp_path / "沙丘"
    s1 = show1 / "Season 01"
    s2 = show1 / "Season 02"
    s1.mkdir(parents=True)
    s2.mkdir(parents=True)
    tvshow_nfo = show1 / "tvshow.nfo"
    poster = show1 / "poster.jpg"
    tvshow_nfo.write_text("<tvshow/>", encoding="utf-8")
    poster.write_bytes(b"img")
    ep1 = s1 / "S01E01.strm"
    ep2 = s2 / "S02E01.strm"
    ep1.write_text("http://127.0.0.1/dl2/quark/%E6%B2%99%E4%B8%98/Season%2001/S01E01.mkv", encoding="utf-8")
    ep2.write_text("http://127.0.0.1/dl2/quark/%E6%B2%99%E4%B8%98/Season%2002/S02E01.mkv", encoding="utf-8")

    show2 = tmp_path / "沙丘2"
    show2.mkdir(parents=True)
    s2_strm = show2 / "S01E01.strm"
    s2_strm.write_text("http://127.0.0.1/dl2/quark/%E6%B2%99%E4%B8%982/Season%2001/S01E01.mkv", encoding="utf-8")

    # 1. _find_strm_dirs 按路径段匹配，不能因 "沙丘" 误中 "沙丘2"
    matched_dirs = library_delete._find_strm_dirs(tmp_path, "/媒体库/沙丘")
    assert s1 in matched_dirs
    assert show2 not in matched_dirs

    # 2. _find_strm_files 尾段包含父目录上下文，不能误中其他剧同名集
    matched_files = library_delete._find_strm_files(tmp_path, "/媒体库/沙丘/Season 01/S01E01.mkv")
    assert ep1 in matched_files
    assert s2_strm not in matched_files

    # 3. 删除 Season 01 唯一一集后，Season 02 仍在，tvshow.nfo / poster.jpg / manifest 全部保留
    library_delete._cleanup_episode_sidecars([ep1], strm_root=tmp_path)
    assert tvshow_nfo.exists()
    assert poster.exists()
    assert ep2.exists()
    assert manifest.exists()

    # 4. 即使季目录直接位于 strm_root 下，_cleanup_work_level 也绝不碰 strm_root 或 manifest
    direct_season = tmp_path / "Season 99"
    direct_season.mkdir()
    direct_season.rmdir()
    removed = library_delete._cleanup_work_level([direct_season], strm_root=tmp_path)
    assert manifest.exists()
    assert str(manifest) not in removed


# =============================================================================
# P0-4 (B-09): applier replace 同目录同名不自毁 & 移动失败恢复旧目标
# =============================================================================


def test_p0_4_applier_replace_no_self_delete_and_restores_on_move_failure():
    # Case A: 同目录同名且就是源文件自身 (fid == "f_self")，绝不能删除自己
    class _SelfAdapter:
        supports_move = True
        delete_called = False

        def ls_dir(self, pdir_fid, max_items=0):
            return {"code": 0, "data": {"list": [{"fid": "f_self", "file_name": "Movie (2024).mkv", "dir": False}]}}

        def delete(self, fids):
            self.delete_called = True
            return {"code": 0}

    a1 = _SelfAdapter()
    out1 = applier.execute_item(
        a1,
        fid="f_self",
        origin_name="Movie (2024).mkv",
        target_name="Movie (2024).mkv",
        rel_dir="",
        target_root="/Movies",
        conflict_policy="replace",
        dry_run=False,
        dir_cache={"/Movies": "dir_movies"},
    )
    assert out1.status == "applied"
    assert a1.delete_called is False

    # Case B: 存在旧目标文件 "f_old"，但 move_files 失败 → 必须把暂存的旧目标恢复原名且不删除
    class _FailingMoveAdapter:
        supports_move = True

        def __init__(self):
            self.renamed: list[tuple[str, str]] = []
            self.deleted: list[list[str]] = []

        def ls_dir(self, pdir_fid, max_items=0):
            return {"code": 0, "data": {"list": [{"fid": "f_old", "file_name": "Movie (2024).mkv", "dir": False}]}}

        def rename(self, fid, new_name):
            self.renamed.append((fid, new_name))
            return {"code": 0}

        def move_files(self, fids, to_pdir_fid):
            return {"code": 500, "message": "upstream move failed"}

        def delete(self, fids):
            self.deleted.append(list(fids))
            return {"code": 0}

    a2 = _FailingMoveAdapter()
    out2 = applier.execute_item(
        a2,
        fid="f_new",
        origin_name="Movie (2024).mkv",
        target_name="Movie (2024).mkv",
        rel_dir="",
        target_root="/Movies",
        conflict_policy="replace",
        dry_run=False,
        dir_cache={"/Movies": "dir_movies"},
        retries=1,
    )
    assert out2.status == "failed"
    assert a2.deleted == [], "移动失败时绝不能删除旧目标"
    assert any(fid == "f_old" and name.startswith(".replace_bak_") for fid, name in a2.renamed)
    assert a2.renamed[-1] == ("f_old", "Movie (2024).mkv"), "移动失败后必须把旧目标恢复原名"


# =============================================================================
# P0-5 (B-07 & B-10): native_cas 列名修复 & ai_agent 审批并发防双执行 + tool 回滚
# =============================================================================


def test_p0_5_native_cas_fast_compute_only_cache_miss_updates_last_error(tmp_path, monkeypatch):
    cas_db = tmp_path / "cas_test.db"
    monkeypatch.setattr(native_cas, "_resolve_store_db_path", lambda: cas_db)

    conn = native_cas._connect_db()
    try:
        now = native_cas._now_iso()
        conn.execute(
            """
            INSERT INTO dl302_cas_tasks (
                task_id, drive_type, account, base_path, options_json, status,
                total_items, done_items, failed_items, skipped_items,
                total_bytes, done_bytes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("t_p0_5", "quark", "测试夸克", "/媒体库", "{}", "queued", 1, 0, 0, 0, 1024, 0, now, now),
        )
        conn.execute(
            """
            INSERT INTO dl302_cas_task_items (
                task_id, file_id, file_path, name, size, status, stage,
                stage_done, stage_total, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("t_p0_5", "fid1", "/媒体库/a.mkv", "a.mkv", 1024, "pending", "queued", 0, 1024, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(native_cas, "lookup_cached_hashes", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.dl302_cas.refresh_dl302_cas_output_directory_cache", lambda *a, **kw: None)

    native_cas._execute_cas_task_worker(
        "t_p0_5",
        account_id=1,
        drive_type="quark",
        account_name="测试夸克",
        base_paths=["/媒体库"],
        cas_root_dir=str(tmp_path / "cas_out"),
        fast_compute=True,
        fast_compute_only=True,
    )

    conn = native_cas._connect_db()
    try:
        item = conn.execute("SELECT status, stage, last_error FROM dl302_cas_task_items WHERE task_id = 't_p0_5'").fetchone()
        task = conn.execute("SELECT status, skipped_items, failed_items FROM dl302_cas_tasks WHERE task_id = 't_p0_5'").fetchone()
        assert item["status"] == "skipped"
        assert item["stage"] == "skipped_no_cached_hash"
        assert "fast_compute_only" in (item["last_error"] or "")
        assert task["skipped_items"] == 1
        assert task["failed_items"] == 0
    finally:
        conn.close()


def test_p0_5_ai_agent_concurrent_double_approve_executes_once_and_tool_rollback(tmp_path, monkeypatch):
    # 使用独立文件型 SQLite 测试真实跨连接并发审批原子 CAS
    db_file = tmp_path / "agent_cas.db"
    eng = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    LocalSession = sessionmaker(bind=eng, autoflush=False, autocommit=False)

    with LocalSession() as db:
        user = User(username="admin_cas", email="a@local", hashed_password="x", is_active=True)
        db.add(user)
        db.flush()
        sess = AgentSession(user_id=user.id, title="CAS Test")
        db.add(sess)
        db.flush()
        ap = AgentActionApproval(
            session_id=sess.id,
            user_id=user.id,
            tool_call_id="tc_1",
            tool_name="fake_write_tool",
            risk_level="high",
            title="CAS Test Approval",
            arguments_json="{}",
            summary="test",
            status="pending",
        )
        db.add(ap)
        db.commit()
        user_id = int(user.id)
        approval_id = int(ap.id)

    exec_count = 0
    exec_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def _fake_execute_tool(db, current, name, args):
        nonlocal exec_count
        with exec_lock:
            exec_count += 1
        return {"ok": True, "executed": exec_count}

    monkeypatch.setattr(ai_agent_runtime, "execute_tool", _fake_execute_tool)

    outcomes: list[tuple[str, str]] = []

    def _worker():
        with LocalSession() as s:
            u = s.get(User, user_id)
            cur = CurrentUser(user=u, roles={"admin"}, permissions={PLUGIN_WRITE})
            barrier.wait(timeout=5)
            try:
                ai_agent_runtime.approve_action(s, current=cur, approval_id=approval_id)
                outcomes.append(("ok", ""))
            except ApiError as exc:
                outcomes.append(("err", exc.code))

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert exec_count == 1, f"并发双审批必须严格仅执行 1 次，实际={exec_count}"
    assert sorted(o[0] for o in outcomes) == ["err", "ok"]
    assert any(code == "AI_AGENT_APPROVAL_ALREADY_DECIDED" for status, code in outcomes if status == "err")

    # 验证 tools.execute_tool 异常时主动回滚脏会话
    rolled_back = {"called": False}

    class _FakeDb:
        def rollback(self):
            rolled_back["called"] = True

    def _boom_handler(db, current, args):
        raise RuntimeError("db integrity boom")

    fake_spec = ai_agent_tools.AgentToolSpec(
        name="_test_boom_tool",
        category="system_drive",
        category_label="系统",
        label="测试异常工具",
        description="boom",
        default_risk="read",
        required_permission=None,
        parameters={"type": "object", "properties": {}},
        handler=_boom_handler,
    )
    monkeypatch.setitem(ai_agent_tools.TOOL_MAP, "_test_boom_tool", fake_spec)
    cur = CurrentUser(user=SimpleNamespace(id=1, username="u"), roles={"admin"}, permissions=set())
    res = ai_agent_tools.execute_tool(_FakeDb(), cur, "_test_boom_tool", {})
    assert res["ok"] is False
    assert rolled_back["called"] is True

    eng.dispose()


# =============================================================================
# P0-6 (M-01 ~ M-07): 七项核心安全边界加固
# =============================================================================


def test_p0_6_m01_net_safety_ipv4_mapped_cgnat_trailing_dot_dns_fail_closed(monkeypatch):
    import socket

    # IPv4-mapped IPv6 元数据与回环
    with pytest.raises(ValueError):
        validate_outbound_url("http://[::ffff:100.100.100.200]/latest", allow_private_networks=True)
    with pytest.raises(ValueError):
        validate_outbound_url("http://[::ffff:127.0.0.1]/", allow_private_networks=True, allow_loopback=False)
    # CGNAT 100.64.0.0/10 公网策略下拦截
    with pytest.raises(ValueError):
        validate_outbound_url("http://100.64.0.1/", allow_private_networks=False)
    # 尾随点绕过 localhost.
    with pytest.raises(ValueError):
        validate_outbound_url("http://localhost./", allow_loopback=False)
    # 公网默认 resolve_dns=True 且 DNS 失败 Fail-Closed
    def _fail_dns(*args, **kwargs):
        raise socket.gaierror("dns failed")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_dns)
    with pytest.raises(ValueError):
        validate_outbound_url("https://nonexistent-p0.example.invalid/", allow_private_networks=False)


def test_p0_6_m02_proxy_targets_resource_search_plugins_and_bounded_read(db_session):
    # 反代目标禁止指向本机后端 :8000 / 127.0.0.1 / localhost
    with pytest.raises(ApiError):
        dl302_settings.validate_proxy_targets([
            {"name": "bad1", "type": "emby", "target_url": "http://127.0.0.1:8000", "listen_addr": ":8097"}
        ])
    with pytest.raises(ApiError):
        dl302_settings.validate_proxy_targets([
            {"name": "bad2", "type": "emby", "target_url": "http://localhost:8000", "listen_addr": ":8097"}
        ])

    # resource_search 全部 provider 均校验 server/rss_url
    with pytest.raises(ApiError):
        resource_search.update_source(db_session, "torznab", {"server": "http://169.254.169.254/latest"})
    with pytest.raises(ApiError):
        resource_search.update_source(db_session, "magnet_rss", {"server": "http://169.254.169.254/feed.xml"})

    # plugins 大写 HTTP:// 与 host_port 校验
    plugins_service.refresh_plugins(db_session)
    all_plugins = plugins_service.list_plugins(db_session)
    if all_plugins:
        pk = all_plugins[0].plugin_key
        with pytest.raises(ApiError):
            plugins_service.update_plugin(db_session, pk, config={"url": "HTTP://169.254.169.254/meta"})
        with pytest.raises(ApiError):
            plugins_service.update_plugin(db_session, pk, config={"host_port": "169.254.169.254:80"})

    # 有界读取超限截断
    class _HugeResp:
        headers = {}

        def iter_content(self, chunk_size=65536):
            for _ in range(10):
                yield b"x" * 1024

    with pytest.raises(ValueError):
        safe_read_bounded_response(_HugeResp(), max_bytes=2048)


def test_p0_6_m03_custom_plugins_admin_only_and_ast_blocks_os_format():
    # 非 admin（哪怕有 ROLE_WRITE）被拒绝
    non_admin = CurrentUser(
        user=SimpleNamespace(id=2, username="ops"),
        roles={"operator"},
        permissions={PLUGIN_WRITE, ROLE_WRITE},
    )
    with pytest.raises(ApiError) as exc_info:
        custom_plugins.ensure_custom_plugin_upload_allowed(non_admin)
    assert exc_info.value.http_status == 403

    admin_user = CurrentUser(
        user=SimpleNamespace(id=1, username="admin"),
        roles={"admin"},
        permissions={PLUGIN_WRITE},
    )
    custom_plugins.ensure_custom_plugin_upload_allowed(admin_user)

    # AST 拦截 logging.os.system 与 str.format 属性遍历
    src_os = "import logging\nclass P:\n  def run(self):\n    logging.os.system('id')\n"
    issues_os = custom_plugins._scan_ast_security(custom_plugins.ast.parse(src_os))
    assert issues_os, "logging.os.system 必须被 AST 安全扫描拦截"

    src_fmt = "class P:\n  def run(self, x):\n    return '{0.__class__}'.format(x)\n"
    issues_fmt = custom_plugins._scan_ast_security(custom_plugins.ast.parse(src_fmt))
    assert issues_fmt, "str.format 属性遍历必须被 AST 安全扫描拦截"


def test_p0_6_m04_cross_origin_url_change_forbids_inheriting_secrets(db_session, monkeypatch):
    # 避免外部 DNS 在离线单测环境阻塞，模拟公网 IP 解析
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    # 1. AI Agent 配置 & 测试连接
    ai_agent_config.save_agent_config(
        db_session,
        {"use_shared_ai_config": False, "base_url": "https://a.example.com/v1", "api_key": "sk-secret-aaa"},
    )
    with pytest.raises(ValueError):
        ai_agent_config.save_agent_config(
            db_session,
            {"base_url": "https://evil.example.com/v1", "api_key": "***"},
        )
    with pytest.raises(ValueError):
        ai_agent_config.test_agent_connection(
            db_session,
            override={"use_shared_ai_config": False, "base_url": "https://evil.example.com/v1", "api_key": ""},
        )

    # 2. AI 识别配置
    ai_provider.save_ai_config(
        db_session,
        {"base_url": "https://a.example.com/v1", "api_key": "sk-secret-bbb"},
    )
    with pytest.raises(ValueError):
        ai_provider.save_ai_config(
            db_session,
            {"base_url": "https://evil.example.com/v1"},
        )

    # 3. 企微智能体 api_origin
    wecom_agent.save_wecom_agent_config(
        db_session,
        {"api_origin": "https://qyapi.weixin.qq.com", "corp_secret": "wecom-real-secret"},
    )
    with pytest.raises(ValueError):
        wecom_agent.save_wecom_agent_config(
            db_session,
            {"api_origin": "https://evil.example.com", "corp_secret": "***"},
        )

    # 4. 媒体库目标 PATCH
    mt = ExternalMediaTarget(
        name="emby_main",
        kind="emby",
        url="https://emby-a.example.com:8096",
        token="real-emby-token",
        enabled=True,
    )
    db_session.add(mt)
    db_session.commit()
    fake_req = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    fake_cur = CurrentUser(user=SimpleNamespace(id=1, username="admin"), roles={"admin"}, permissions=set())
    with pytest.raises(ApiError) as exc_info:
        media_targets_route.update_target(
            mt.id,
            fake_req,
            MediaTargetUpdateIn(url="https://evil.example.com:8096", token="***"),
            current=fake_cur,
            db=db_session,
        )
    assert exc_info.value.http_status == 400

    # 5. 资源搜索源
    resource_search.update_source(
        db_session,
        "juying",
        {"server": "https://a.example.com", "token": "real-juying-key"},
    )
    with pytest.raises(ApiError) as exc_info:
        resource_search.update_source(
            db_session,
            "juying",
            {"server": "https://evil.example.com", "token": "***"},
        )
    assert exc_info.value.http_status == 400

    # 6. 通知设置
    notif_settings.update_notification_setting(
        db_session,
        config={"TG_API_HOST": "https://api.telegram.org", "TG_BOT_TOKEN": "123456:real-bot-token"},
    )
    with pytest.raises(ApiError) as exc_info:
        notif_settings.update_notification_setting(
            db_session,
            config={"TG_API_HOST": "https://evil.example.com", "TG_BOT_TOKEN": "***"},
        )
    assert exc_info.value.http_status == 400

    # 7. 插件 & 同步插件
    plugins_service.refresh_plugins(db_session)
    plist = plugins_service.list_plugins(db_session)
    if plist:
        pk = plist[0].plugin_key
        plugins_service.update_plugin(db_session, pk, config={"url": "https://a.example.com", "api_key": "secret-1"})
        with pytest.raises(ApiError) as exc_info:
            plugins_service.update_plugin(db_session, pk, config={"url": "https://evil.example.com", "api_key": "***"})
        assert exc_info.value.http_status == 400

    sync_plugins_service.refresh_sync_plugins(db_session)
    splist = sync_plugins_service.list_sync_plugins(db_session)
    if splist:
        spk = splist[0].plugin_key
        sync_plugins_service.update_sync_plugin(db_session, spk, config={"url": "https://a.example.com", "token": "secret-2"})
        with pytest.raises(ApiError) as exc_info:
            sync_plugins_service.update_sync_plugin(db_session, spk, config={"url": "https://evil.example.com"})
        assert exc_info.value.http_status == 400


def test_p0_6_m05_media_target_extra_config_masked_and_backup_sanitized(db_session, tmp_path):
    mt = ExternalMediaTarget(
        name="fnv_main",
        kind="fnv",
        url="http://192.168.1.50:5666",
        token="tok-123",
        extra_config_json=json.dumps(
            {"guid": "lib-01", "password": "plain-fnv-password", "secret_string": "fnv-secret-xyz"}
        ),
        enabled=True,
    )
    db_session.add(mt)
    db_session.commit()

    out = media_targets_route._to_out(mt)
    assert out.extra_config is not None
    assert out.extra_config["guid"] == "lib-01"
    assert out.extra_config["password"] != "plain-fnv-password"
    assert out.extra_config["secret_string"] != "fnv-secret-xyz"

    # 备份副本脱敏同样清洗 extra_config_json
    snap = tmp_path / "snap.db"
    conn = sqlite3.connect(str(snap))
    try:
        conn.execute(
            "CREATE TABLE external_media_targets (id INTEGER PRIMARY KEY, token TEXT, password TEXT, secret TEXT, api_key TEXT, extra_config_json TEXT)"
        )
        conn.execute(
            "INSERT INTO external_media_targets VALUES (1, 't', 'p', 's', 'k', ?)",
            (json.dumps({"guid": "lib-01", "password": "plain-fnv-password", "api_key": "fnv-key"}),),
        )
        conn.commit()
        backup_restore._scrub_sqlite_snapshot_secrets(conn)
        conn.commit()
        row = conn.execute("SELECT token, extra_config_json FROM external_media_targets WHERE id = 1").fetchone()
        assert row[0] == ""
        parsed = json.loads(row[1])
        assert parsed["guid"] == "lib-01"
        assert parsed["password"] == "***"
        assert parsed["api_key"] == "***"
    finally:
        conn.close()


def test_p0_6_m06_declarative_config_import_guardrails(db_session):
    # 1. 未知/受保护 system_configs 键必须拒绝
    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {"system_configs": {"webpush_vapid": '{"private_key":"x"}'}},
            dry_run=False,
        )

    # 2. 白名单 system_configs 内嵌 "***" 不得覆写已有密钥
    db_session.add(
        SystemConfig(
            config_key="outbound_proxy",
            config_json=json.dumps({"enabled": True, "password": "real-proxy-password"}),
        )
    )
    db_session.commit()
    backup_restore.import_declarative_config(
        db_session,
        {"system_configs": {"outbound_proxy": json.dumps({"enabled": False, "password": "***"})}},
        dry_run=False,
    )
    db_session.commit()
    row = db_session.query(SystemConfig).filter(SystemConfig.config_key == "outbound_proxy").first()
    parsed = json.loads(row.config_json)
    assert parsed["enabled"] is False
    assert parsed["password"] == "real-proxy-password"

    # 3. 本地监控源非法系统目录拒绝
    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {"monitor_sources": [{"name": "bad_local", "source_type": "local", "dir_path": "/etc"}]},
            dry_run=False,
        )

    # 4. 媒体库目标非法出网 URL 拒绝
    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {"media_targets": [{"name": "bad_mt", "kind": "emby", "url": "http://169.254.169.254/latest"}]},
            dry_run=False,
        )


def test_p0_6_m07_setup_token_proxy_header_and_per_username_rate_limit(db_session, tmp_path, monkeypatch):
    # 1. setup_token 在携带代理头时不豁免（即使直连 peer 是 127.0.0.1）
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("ALLOW_OPEN_SETUP", raising=False)
    monkeypatch.delenv("SETUP_TOKEN", raising=False)
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "setup_token", "")
    monkeypatch.setattr(setup_route, "_auto_setup_token_path", lambda: tmp_path / ".setup_token")

    req_proxied = SimpleNamespace(
        headers={"x-forwarded-for": "203.0.113.5"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    tok, required = setup_route._resolve_required_setup_token(req_proxied)
    assert required is True
    assert len(tok) >= 16

    req_direct = SimpleNamespace(
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    _tok2, required2 = setup_route._resolve_required_setup_token(req_direct)
    assert required2 is False

    # 2. 登录按用户名维度限流（伪造轮换 IP 依然被锁）
    auth_route._LOGIN_FAILURES.clear()
    auth_route._LOGIN_USER_FAILURES.clear()
    for i in range(auth_route._LOGIN_USER_MAX_FAILURES):
        auth_route._record_login_failure(f"victim@10.0.0.{i}", username_key="victim")
    with pytest.raises(ApiError) as exc_info:
        auth_route._check_login_rate_limit("victim@10.99.99.99", username_key="victim")
    assert exc_info.value.http_status == 429
    assert exc_info.value.code == "AUTH_RATE_LIMITED"
    auth_route._LOGIN_FAILURES.clear()
    auth_route._LOGIN_USER_FAILURES.clear()

    # 3. WebDAV 按用户名维度限流（轮换 IP 依然触发 rate_limited）
    webdav_accounts._AUTH_FAILURES.clear()
    webdav_accounts._AUTH_USER_FAILURES.clear()
    webdav_accounts.save_webdav_global_config(
        db_session,
        {"enabled": True, "max_auth_failures_per_minute": 3},
    )
    webdav_accounts.create_webdav_account(
        db_session,
        username="davuser",
        password="correct-password-123",
    )
    bad_hdr = "Basic " + base64.b64encode(b"davuser:wrong-pwd").decode("ascii")
    for i in range(3):
        acc, reason = webdav_accounts.authenticate_webdav_basic(
            db_session, bad_hdr, client_ip=f"198.51.100.{i + 1}"
        )
        assert acc is None
        assert reason == "invalid_credentials"
    acc4, reason4 = webdav_accounts.authenticate_webdav_basic(
        db_session, bad_hdr, client_ip="198.51.100.250"
    )
    assert acc4 is None
    assert reason4 == "rate_limited"
    webdav_accounts._AUTH_FAILURES.clear()
    webdav_accounts._AUTH_USER_FAILURES.clear()


# ---------------------------------------------------------------------------
# Batch P0 复审补洞回归测试（P0-R1 ~ P0-R9）
# ---------------------------------------------------------------------------


def test_p0_r1_baidu_path_fid_replace_does_not_delete_new_file():
    from app.extensions.adapters.baidu_adapter import BaiduAdapter
    from app.services.monitor_organize import applier

    # 1. BaiduAdapter.rename() 必须返回 data.fid = new_path
    ba = BaiduAdapter.__new__(BaiduAdapter)
    ba._session = object()
    ba._resolve_fid_to_path = lambda fid: fid
    ba._api_file_operate = lambda op, params: {"errno": 0}
    resp = ba.rename("/Media/Ep1.mkv", ".replace_bak_12345678_Ep1.mkv")
    assert resp["code"] == 0
    assert resp["data"]["fid"] == "/Media/.replace_bak_12345678_Ep1.mkv"
    assert resp["data"]["file_name"] == ".replace_bak_12345678_Ep1.mkv"

    # 2. 即使路径型适配器 rename() 未返回 data.fid（模拟旧契约），applier 也不得误删落盘后的新文件
    class _PathFidAdapter:
        def __init__(self, *, fail_move: bool = False):
            self.fail_move = fail_move
            self.files: dict[str, str] = {
                "/Inbox/Ep1.mkv": "NEW_4K_CONTENT",
                "/Media/Ep1.mkv": "OLD_720P_CONTENT",
            }
            self.deleted: list[str] = []

        def get_fids(self, paths):
            return [{"file_path": p, "fid": p} for p in paths]

        def ls_dir(self, pdir_fid, max_items=0):
            prefix = pdir_fid.rstrip("/") + "/"
            items = []
            for p in list(self.files.keys()):
                if p.startswith(prefix) and "/" not in p[len(prefix) :]:
                    items.append({"fid": p, "file_name": p[len(prefix) :], "is_dir": False})
            return {"code": 0, "data": {"list": items}}

        def rename(self, fid, new_name):
            assert fid in self.files, f"rename target missing: {fid}"
            parent = fid.rsplit("/", 1)[0] or "/"
            new_path = f"{parent.rstrip('/')}/{new_name}"
            self.files[new_path] = self.files.pop(fid)
            # 刻意不返回 data.fid，验证 applier 自动推导新占位路径
            return {"code": 0, "message": "success"}

        def move_files(self, fids, to_pdir_fid):
            if self.fail_move:
                return {"code": 500, "message": "mock move failed"}
            for f in fids:
                name = f.rsplit("/", 1)[-1]
                dst = f"{to_pdir_fid.rstrip('/')}/{name}"
                self.files[dst] = self.files.pop(f)
            return {"code": 0, "message": "success"}

        def delete(self, fids):
            for f in fids:
                self.deleted.append(f)
                self.files.pop(f, None)
            return {"code": 0, "message": "success"}

    ad_ok = _PathFidAdapter(fail_move=False)
    out_ok = applier.execute_item(
        ad_ok,
        fid="/Inbox/Ep1.mkv",
        origin_name="Ep1.mkv",
        target_name="Ep1.mkv",
        rel_dir="",
        target_root="/Media",
        conflict_policy="replace",
        dry_run=False,
        dir_cache={"/Media": "/Media"},
        retries=1,
    )
    assert out_ok.status == "applied"
    assert ad_ok.files == {"/Media/Ep1.mkv": "NEW_4K_CONTENT"}
    assert "/Media/Ep1.mkv" not in ad_ok.deleted
    assert len(ad_ok.deleted) == 1 and ad_ok.deleted[0].startswith("/Media/.replace_bak_")

    # 3. 移动失败时，路径型占位旧文件必须能准确还原回 /Media/Ep1.mkv 且原新文件保留在 /Inbox/Ep1.mkv
    ad_fail = _PathFidAdapter(fail_move=True)
    out_fail = applier.execute_item(
        ad_fail,
        fid="/Inbox/Ep1.mkv",
        origin_name="Ep1.mkv",
        target_name="Ep1.mkv",
        rel_dir="",
        target_root="/Media",
        conflict_policy="replace",
        dry_run=False,
        dir_cache={"/Media": "/Media"},
        retries=1,
    )
    assert out_fail.status == "failed"
    assert ad_fail.files["/Media/Ep1.mkv"] == "OLD_720P_CONTENT"
    assert ad_fail.files["/Inbox/Ep1.mkv"] == "NEW_4K_CONTENT"
    assert ad_fail.deleted == []

    # 4. 硬断言绝不放行与 dest_path 或 move_fid 相同的待删 fid
    safe = applier._filter_safe_backup_fids(
        [("/Media/Ep1.mkv", "Ep1.mkv"), ("/Media/.replace_bak_ok_Ep1.mkv", "Ep1.mkv")],
        dest_path="/Media/Ep1.mkv",
        move_fid="/Inbox/Ep1.mkv",
        source_fid="/Inbox/Ep1.mkv",
    )
    assert safe == ["/Media/.replace_bak_ok_Ep1.mkv"]


def test_p0_r2_library_delete_season_isolation_and_sidecars_manifest_guard(tmp_path):
    from app.services import library_delete

    root = tmp_path / "strm"
    show_a_s1 = root / "TV" / "ShowA" / "Season 01"
    show_b_s1 = root / "TV" / "ShowB" / "Season 01"
    dune_dir = root / "沙丘"
    dune2_dir = root / "沙丘2"
    for d in (show_a_s1, show_b_s1, dune_dir, dune2_dir):
        d.mkdir(parents=True, exist_ok=True)

    (show_a_s1 / "S01E01.strm").write_text("http://127.0.0.1/dl2/quark/TV/ShowA/Season 01/S01E01.mkv", encoding="utf-8")
    (show_b_s1 / "S01E01.strm").write_text("http://127.0.0.1/dl2/quark/TV/ShowB/Season 01/S01E01.mkv", encoding="utf-8")
    (dune_dir / "沙丘.strm").write_text("http://127.0.0.1/dl2/quark/沙丘/沙丘.mkv", encoding="utf-8")
    (dune2_dir / "沙丘2.strm").write_text("http://127.0.0.1/dl2/quark/沙丘2/沙丘2.mkv", encoding="utf-8")

    # 1. 删 /TV/ShowA/Season 01 绝不误中 ShowB/Season 01
    hits_s1 = library_delete._find_strm_dirs(root, "/TV/ShowA/Season 01")
    assert hits_s1 == [show_a_s1]

    # 2. 剥离扫描根后的独立作品名仍可精准命中且不误中 沙丘2
    hits_dune = library_delete._find_strm_dirs(root, "/媒体库/沙丘")
    assert hits_dune == [dune_dir]

    # 3. _cleanup_sidecars 必须保护 strm_root 本身与 .dl302_strm_manifest_*
    root_manifest = root / ".dl302_strm_manifest_auto.json"
    root_manifest.write_text('["a.strm"]', encoding="utf-8")
    work_manifest = dune_dir / ".dl302_strm_manifest_auto.json"
    work_manifest.write_text('["b.strm"]', encoding="utf-8")
    work_nfo = dune_dir / "movie.nfo"
    work_nfo.write_text("<movie/>", encoding="utf-8")

    # 未传 strm_root -> Fail-Closed 什么都不删
    res_no_root = library_delete._cleanup_sidecars([root, dune_dir])
    assert res_no_root == {"removed_files": 0, "removed_dirs": 0}
    assert root_manifest.exists() and work_nfo.exists()

    # 传入 strm_root -> 跳过 root 本身与子目录里的 manifest，仅清合法刮削产物
    res_with_root = library_delete._cleanup_sidecars([root, dune_dir], strm_root=root)
    assert res_with_root["removed_files"] == 1
    assert root_manifest.exists(), "strm_root 下的 manifest 绝不可被 _cleanup_sidecars 删除"
    assert work_manifest.exists(), "子目录中的 manifest 同样必须跳过"
    assert not work_nfo.exists()


def test_p0_r3_strm_root_traversal_blocked_and_reconcile_route_400(db_session, tmp_path, monkeypatch):
    from app.api.routes import dl302_settings as dl302_settings_route
    from app.services import dl302_strm as strm_mod

    allowed_dir = tmp_path / "media_only"
    allowed_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(allowed_dir))

    # 1. /strm/../tmp/escape 必须被 validate_strm_root_path 与 validate_strm_root_dir 拦截
    with pytest.raises(ValueError):
        validate_strm_root_path("/strm/../tmp/escape")
    with pytest.raises(ApiError) as exc_info:
        dl302_settings.validate_strm_root_dir("/strm/../tmp/escape")
    assert exc_info.value.http_status == 400

    # 2. POST /api/dl302/strm/reconcile 路由捕获 ValueError 返回 400 STRM_ROOT_OUT_OF_BOUNDS
    monkeypatch.setattr(
        strm_mod,
        "reconcile_orphan_strm_files",
        lambda *a, **kw: (_ for _ in ()).throw(ValueError("安全限制：STRM 目录越界")),
    )
    fake_req = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    fake_cur = CurrentUser(user=SimpleNamespace(id=1, username="admin"), roles={"admin"}, permissions=set())
    with pytest.raises(ApiError) as route_exc:
        dl302_settings_route.post_dl302_strm_reconcile(
            request=fake_req,
            dry_run=True,
            current=fake_cur,
            db=db_session,
        )
    assert route_exc.value.http_status == 400
    assert route_exc.value.code == "STRM_ROOT_OUT_OF_BOUNDS"


def test_p0_r4_default_private_outbound_still_resolves_dns_for_metadata_and_loopback(monkeypatch):
    import socket

    monkeypatch.setenv("OUTBOUND_ALLOW_PRIVATE_NETWORKS", "1")
    monkeypatch.setenv("OUTBOUND_ALLOW_LOOPBACK", "0")

    def _fake_getaddrinfo(host, port, *a, **kw):
        if host == "meta.evil.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]
        if host == "aliyun-meta.evil.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.100.100.200", port))]
        if host == "local.evil.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        if host == "lan.internal.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", port))]
        raise socket.gaierror(11001, "getaddrinfo failed")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    # 默认 allow_private=True 下，解析到云元数据 / 回环的域名一律拦截
    with pytest.raises(ValueError):
        validate_outbound_url("http://meta.evil.example/latest/meta-data/")
    with pytest.raises(ValueError):
        validate_outbound_url("http://aliyun-meta.evil.example/latest/meta-data/")
    with pytest.raises(ValueError):
        validate_outbound_url(
            "http://local.evil.example:8000/api/health",
            allow_private_networks=True,
            allow_loopback=False,
        )

    # 正常局域网私有域名仍放行
    assert validate_outbound_url("http://lan.internal.example:8096") == "http://lan.internal.example:8096"

    # DNS OSError：无点号容器短主机名在内网默认模式放行，带点号外部域名与显式 resolve_dns=True 一律 Fail-Closed
    assert validate_outbound_url("http://emby:8096") == "http://emby:8096"
    with pytest.raises(ValueError):
        validate_outbound_url("http://unresolvable.evil.example:8096")
    with pytest.raises(ValueError):
        validate_outbound_url("http://emby:8096", resolve_dns=True)


def test_p0_r5_cross_origin_default_notification_origin_and_nested_media_target_extra(db_session, monkeypatch):
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    # 1. 通知渠道未设 TG_API_HOST（走默认 https://api.telegram.org），但已有 TG_BOT_TOKEN 时跨源改 TG_API_HOST 必须拒绝
    notif_settings.update_notification_setting(
        db_session,
        config={"TG_BOT_TOKEN": "123456:REAL_TG_SECRET"},
    )
    with pytest.raises(ApiError) as exc_tg:
        notif_settings.update_notification_setting(
            db_session,
            config={"TG_API_HOST": "https://evil.example", "TG_BOT_TOKEN": "***"},
        )
    assert exc_tg.value.http_status == 400

    # QYWX_ORIGIN 同理（默认 https://qyapi.weixin.qq.com）
    notif_settings.update_notification_setting(
        db_session,
        config={"QYWX_KEY": "REAL_QYWX_SECRET"},
    )
    with pytest.raises(ApiError) as exc_qy:
        notif_settings.update_notification_setting(
            db_session,
            config={"QYWX_ORIGIN": "https://evil.example"},
        )
    assert exc_qy.value.http_status == 400

    # 2. media_targets 嵌套 extra_config 跨源继承旧密钥必须 400 拒绝
    mt = ExternalMediaTarget(
        name="fnv_nested",
        kind="fnv",
        url="https://fnv-a.example.com:5666",
        extra_config_json=json.dumps({"auth": {"fnos_token": "REAL_FNOS_SECRET"}}),
        enabled=True,
    )
    db_session.add(mt)
    db_session.commit()
    fake_req = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    fake_cur = CurrentUser(user=SimpleNamespace(id=1, username="admin"), roles={"admin"}, permissions=set())
    with pytest.raises(ApiError) as exc_nested:
        media_targets_route.update_target(
            mt.id,
            fake_req,
            MediaTargetUpdateIn(
                url="https://evil.example.com:5666",
                extra_config={"auth": {"fnos_token": "***"}},
            ),
            current=fake_cur,
            db=db_session,
        )
    assert exc_nested.value.http_status == 400


def test_p0_r6_declarative_import_system_configs_media_targets_and_local_task_target_root(db_session, monkeypatch):
    import socket
    from app.models.monitor_source import MonitorSource

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    # 1. system_configs["ai_provider"]：阻断元数据 SSRF + 阻断跨源继承旧 api_key + 阻断危险本地路径
    db_session.add(
        SystemConfig(
            config_key="ai_provider",
            config_json=json.dumps({"base_url": "https://a.example.com/v1", "api_key": "sk-REAL-OPENAI-KEY"}),
        )
    )
    db_session.commit()

    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {"system_configs": {"ai_provider": {"base_url": "http://169.254.169.254/v1", "api_key": "***"}}},
            dry_run=False,
        )
    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {"system_configs": {"ai_provider": {"base_url": "https://evil.example.com/v1", "api_key": "***"}}},
            dry_run=False,
        )
    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {"system_configs": {"webdav_server_config": {"strm_root_dir": "/app/backend/data"}}},
            dry_run=False,
        )

    # 2. media_targets 跨源检查覆盖 api_key / password / secret / extra_config_json
    mt_ak = ExternalMediaTarget(
        name="emby_ak_only",
        kind="emby",
        url="https://emby-a.example.com:8096",
        api_key="REAL_EMBY_API_KEY",
        enabled=True,
    )
    mt_extra = ExternalMediaTarget(
        name="fnv_extra_only",
        kind="fnv",
        url="https://fnv-a.example.com:5666",
        extra_config_json=json.dumps({"auth": {"secret": "REAL_EXTRA_SECRET"}}),
        enabled=True,
    )
    db_session.add_all([mt_ak, mt_extra])
    db_session.commit()

    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {"media_targets": [{"name": "emby_ak_only", "kind": "emby", "url": "https://evil.example.com:8096"}]},
            dry_run=False,
        )
    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {
                "media_targets": [
                    {
                        "name": "fnv_extra_only",
                        "kind": "fnv",
                        "url": "https://evil.example.com:5666",
                        "extra_config": {"auth": {"secret": "***"}},
                    }
                ]
            },
            dry_run=False,
        )

    # 3. monitor_organize_tasks 绑定 local 源时强制校验 target_root
    local_src = MonitorSource(
        name="local_inbox",
        source_type="local",
        account_name="local",
        dir_path="/strm/inbox",
        enabled=True,
    )
    db_session.add(local_src)
    db_session.commit()

    with pytest.raises(ValueError):
        backup_restore.import_declarative_config(
            db_session,
            {
                "monitor_organize_tasks": [
                    {
                        "name": "bad_local_org",
                        "source_name": "local_inbox",
                        "target_root": "/etc/cron.d",
                    }
                ]
            },
            dry_run=True,
        )


def test_p0_r7_r8_r9_webdav_reset_lan_8000_allowed_and_no_unused_role_write(monkeypatch):
    from collections import deque
    import socket

    # P0-R7: reset_webdav_runtime_state 必须清空 _AUTH_USER_FAILURES
    webdav_accounts._AUTH_USER_FAILURES.setdefault("stale_user", deque()).append(123456.0)
    assert len(webdav_accounts._AUTH_USER_FAILURES) >= 1
    webdav_accounts.reset_webdav_runtime_state()
    assert len(webdav_accounts._AUTH_USER_FAILURES) == 0

    # P0-R8: 反代目标放行远端局域网 :8000，仅拦截本机回环（含 DNS 指向回环）
    raw_ok = dl302_settings.validate_proxy_targets(
        [{"name": "lan_emby", "type": "emby", "target_url": "http://192.168.1.50:8000", "listen_addr": ":8098"}]
    )
    parsed_ok = json.loads(raw_ok)
    assert parsed_ok[0]["target_url"] == "http://192.168.1.50:8000"

    with pytest.raises(ApiError) as exc_lb:
        dl302_settings.validate_proxy_targets(
            [{"name": "self_api", "type": "generic", "target_url": "http://127.0.0.1:8000", "listen_addr": ":8098"}]
        )
    assert exc_lb.value.http_status == 400

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))],
    )
    with pytest.raises(ApiError) as exc_dns_lb:
        dl302_settings.validate_proxy_targets(
            [{"name": "dns_rebind", "type": "generic", "target_url": "http://rebind.evil.example:8000", "listen_addr": ":8098"}]
        )
    assert exc_dns_lb.value.http_status == 400

    # P0-R9: custom_plugins 模块中已移除孤立未使用的 ROLE_WRITE 导入
    assert not hasattr(custom_plugins, "ROLE_WRITE")
