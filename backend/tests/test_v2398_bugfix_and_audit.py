"""v2.39.8 线上 Bug 与深度审计修复回归测试（Bug-1 + M1–M4 + m1–m7）。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from app.core.crypto import is_encrypted
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.permissions import DRIVE_ACCOUNT_WRITE, NOTIFY_READ, NOTIFY_WRITE, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.main import app
from app.models.ai_agent import AgentActionApproval, AgentMessage, AgentSession
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.strm_scrape import StrmScrapeItem
from app.models.user import User
from app.services import dl2_redirect, dl302_strm, im_agent_bridge, library_health, native_cas
from app.services.ai_agent import runtime as agent_runtime, tools as agent_tools
from app.services.background_jobs import BackgroundJobManager
from app.services.library_repair import service as repair_service
from app.services.monitor_organize import renumber as renumber_service, runner as organize_runner


def _make_admin(db_session) -> CurrentUser:
    user = User(
        username="admin_v2398",
        email="admin_v2398@example.com",
        hashed_password="x",
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return CurrentUser(
        user=user,
        roles=["admin"],
        permissions={TASK_READ, TASK_WRITE, NOTIFY_READ, NOTIFY_WRITE, DRIVE_ACCOUNT_WRITE},
    )


# ---------------------------------------------------------------------------
# Bug-1: 库健康周报在非 /媒体库 目录结构下默认 / 不再 404，并暴露 available_roots
# ---------------------------------------------------------------------------


def test_bug1_library_health_default_root_and_candidates(db_session, tmp_path: Path):
    acc = DriveAccount(name="夸克A", drive_type="quark", enabled=True, cookie="k=v")
    db_session.add(acc)
    db_session.commit()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            full_path="/影视/电影/肖申克的救赎.1994.mkv",
            name="肖申克的救赎.1994.mkv",
            fid="f1",
            is_dir=False,
            size=1024 * 1024 * 100,
        )
    )
    db_session.commit()

    # 1) 默认 "/" 直接放行并返回匹配行数
    matched = library_health.validate_library_health_root(db_session, root="/", strm_root_override=str(tmp_path))
    assert matched == 1

    # 2) 不存在路径仍抛 404，且错误详情含可用顶层目录
    with pytest.raises(ApiError) as ei:
        library_health.validate_library_health_root(db_session, root="/媒体库", strm_root_override=str(tmp_path))
    assert ei.value.http_status == 404
    assert ei.value.code == "LIBRARY_HEALTH_ROOT_NOT_FOUND"
    assert "/影视" in ei.value.message
    detail_obj = json.loads(ei.value.detail or "{}")
    assert "/" in detail_obj["available_roots"]
    assert "/影视" in detail_obj["available_roots"]

    # 3) REST API 空 body POST /api/library-health/scan 默认 root="/" 返回 202，latest 返回 available_roots
    admin = _make_admin(db_session)
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        client = TestClient(app, raise_server_exceptions=False)
        with patch.object(
            library_health,
            "start_library_health_scan_job",
            return_value={"ok": True, "job_id": "job_v2398", "status": "queued", "root": "/"},
        ) as m_start:
            r_scan = client.post("/api/library-health/scan", json={})
            assert r_scan.status_code == 202
            assert r_scan.json()["root_matched_rows"] == 1
            m_start.assert_called_once_with(root="/", send_notify=False)

        r_latest = client.get("/api/library-health/latest")
        assert r_latest.status_code == 200
        body = r_latest.json()
        assert "/" in (body.get("available_roots") or [])
        assert "/影视" in (body.get("available_roots") or [])
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# M1: 播放 Token 鉴权冷启动读库失败时 fail-closed 返回 503
# ---------------------------------------------------------------------------


def test_m1_dl2_token_auth_fail_closed_on_db_error(db_session):
    dl2_redirect.invalidate_dl2_routing_policy_cache()
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        client = TestClient(app, raise_server_exceptions=False)
        with patch(
            "app.services.dl302_settings.load_dl302_config",
            side_effect=RuntimeError("database is locked"),
        ):
            r_dl2 = client.get("/dl2/quark/test/video.mkv", follow_redirects=False)
            assert r_dl2.status_code == 503
            assert r_dl2.json()["code"] == "DL2_CONFIG_UNAVAILABLE"

            r_dl = client.get("/dl/quark/test/video.mkv", follow_redirects=False)
            assert r_dl.status_code == 503
            assert r_dl.json()["code"] == "DL2_CONFIG_UNAVAILABLE"
    finally:
        app.dependency_overrides.clear()
        dl2_redirect.invalidate_dl2_routing_policy_cache()


# ---------------------------------------------------------------------------
# M2: STRM 同步按 root_dir 单一互斥锁，防止后台子集与定时全量并发写同目录
# ---------------------------------------------------------------------------


def test_m2_strm_sync_root_mutex_blocks_subset_and_full_overlap(db_session, tmp_path: Path):
    root_dir = str(tmp_path / "strm_m2")
    cfg = {
        "strm_enabled": True,
        "strm_root_dir": root_dir,
        "strm_prefix_url": "http://127.0.0.1:5115",
    }
    lock_key = dl302_strm._strm_root_lock_key(root_dir)
    with dl302_strm._strm_sync_guard_lock:
        dl302_strm._active_strm_sync_keys.add(lock_key)
    try:
        with patch.object(dl302_strm, "load_effective_strm_config", return_value=cfg):
            # 定时全量 (account_ids=None) 被同 root 锁拦截
            res_full = dl302_strm.run_strm_sync(db_session, mode="full", account_ids=None)
            assert res_full["ok"] is False
            assert res_full["reason"] == "sync_already_running"

            # 指定子集账号 (account_ids=[1, 2]) 同样被同 root 锁拦截
            res_sub = dl302_strm.run_strm_sync(db_session, mode="incremental", account_ids=[1, 2])
            assert res_sub["ok"] is False
            assert res_sub["reason"] == "sync_already_running"

            # 后台提交接口在同临界区亦被同 root 锁拦截
            res_bg = dl302_strm.submit_strm_sync_job(db_session, mode="full", account_ids=[1])
            assert res_bg["ok"] is False
            assert res_bg["reason"] == "sync_already_running"
    finally:
        with dl302_strm._strm_sync_guard_lock:
            dl302_strm._active_strm_sync_keys.discard(lock_key)


# ---------------------------------------------------------------------------
# M3 & m7: 库内重整 STRM/Emby 失败不伪绿 + 定向重刮削防跨剧误匹配
# ---------------------------------------------------------------------------


def test_m3_library_repair_partial_when_strm_or_emby_fails(db_session):
    acc = DriveAccount(name="天翼M3", drive_type="cloud189", enabled=True, cookie="c=1")
    db_session.add(acc)
    db_session.commit()

    fake_adapter = MagicMock()
    fake_adapter.rename.return_value = True
    items = [
        {
            "action": "rename_only",
            "src_path": "/媒体库/电影/old.mkv",
            "dst_path": "/媒体库/电影/New.2024.mkv",
            "src_fid": "fid-1",
            "fid": "fid-1",
            "account_id": acc.id,
        }
    ]
    with (
        patch.object(repair_service.applier, "ensure_dir_path", return_value="dir-1"),
        patch.object(repair_service.applier, "list_dir_names", return_value=[]),
        patch.object(
            repair_service,
            "_refresh_cache_and_rebuild_strm",
            return_value={"ok": True, "cache_refresh_error": "upstream timeout"},
        ),
        patch.object(
            repair_service,
            "_refresh_emby_targets",
            return_value={"ok": False, "failed": 1, "message": "no_enabled_target"},
        ),
    ):
        res = repair_service.apply_library_repair(
            db_session,
            items=items,
            root="/媒体库",
            account_id=acc.id,
            dry_run=False,
            refresh_strm=True,
            refresh_emby=True,
            adapter_override=fake_adapter,
        )
    assert res["moved"] + res["renamed"] == 1
    assert res["ok"] is False
    assert res["status"] == "partial"
    joined_errs = " | ".join(res["errors"])
    assert "缓存刷新失败" in joined_errs
    assert "媒体库刷新" in joined_errs


def test_m7_scoped_strm_scrape_no_cross_show_match_and_rejects_ambiguous(db_session):
    # 剧 A 与剧 B 拥有相同的尾部 Season 01/S01E01.strm
    row_a = StrmScrapeItem(
        rel_path="媒体库/电视剧/剧A/Season 01/S01E01.strm",
        file_name="S01E01.strm",
        status="pending",
    )
    row_b = StrmScrapeItem(
        rel_path="媒体库/电视剧/剧B/Season 01/S01E01.strm",
        file_name="S01E01.strm",
        status="pending",
    )
    db_session.add_all([row_a, row_b])
    db_session.commit()

    captured: list[list[int]] = []

    def _fake_scrape(db, *, item_ids, mode, download_images):
        captured.append(list(item_ids))
        return {"ok": True, "scraped": len(item_ids), "skipped": 0, "failed": 0}

    with (
        patch("app.services.strm_scrape.scraper.refresh_index", return_value=None),
        patch("app.services.strm_scrape.scraper.scrape_items", side_effect=_fake_scrape),
    ):
        # 1) 精准命中剧 A，不误伤剧 B
        res_ok = repair_service._run_scoped_strm_scrape(
            db_session,
            target_paths=["/媒体库/电视剧/剧A/Season 01/S01E01.mkv"],
            overwrite=True,
        )
        assert res_ok["ok"] is True
        assert captured == [[row_a.id]]

        # 2) 剧 C 不存在时，绝不能通过 Season 01/S01E01.strm 误命中剧 A/B
        res_miss = repair_service._run_scoped_strm_scrape(
            db_session,
            target_paths=["/媒体库/电视剧/剧C/Season 01/S01E01.mkv"],
            overwrite=True,
        )
        assert res_miss["ok"] is False
        assert res_miss["matched"] == 0

        # 3) 两账号同路径冲突时直接拒绝
        db_session.add_all(
            [
                StrmScrapeItem(rel_path="账号1/影视/测试/S01E01.strm", file_name="S01E01.strm", status="pending"),
                StrmScrapeItem(rel_path="账号2/影视/测试/S01E01.strm", file_name="S01E01.strm", status="pending"),
            ]
        )
        db_session.commit()
        res_amb = repair_service._run_scoped_strm_scrape(
            db_session,
            target_paths=["/影视/测试/S01E01.mkv"],
            overwrite=True,
        )
        assert res_amb["ok"] is False
        assert "冲突" in res_amb["message"]


# ---------------------------------------------------------------------------
# M4 & m1: AI 参数密文落库 / 消息脱敏 / 高危工具禁止 IM 批准
# ---------------------------------------------------------------------------


def test_m4_and_m1_ai_agent_secrets_encrypted_and_im_high_risk_blocked(db_session):
    admin = _make_admin(db_session)
    # m1: 风险级别核对
    assert agent_tools.TOOL_MAP["update_notification_config"].resolve_risk({}) == "high"
    assert agent_tools.TOOL_MAP["update_wecom_agent_config"].resolve_risk({}) == "high"
    assert agent_tools.TOOL_MAP["manage_drive_account"].resolve_risk({"operation": "disable"}) == "high"
    assert agent_tools.TOOL_MAP["manage_drive_account"].resolve_risk({"operation": "refresh_cache"}) == "medium"
    assert agent_tools.TOOL_MAP["manage_drive_account"].resolve_risk({"operation": "probe"}) == "read"

    # M4: 构造一次 LLM 发起修改企微 Secret 的对话轮次
    sess = AgentSession(user_id=admin.user.id, title="wecom-secret-test")
    db_session.add(sess)
    db_session.commit()
    db_session.refresh(sess)

    plain_secret = "SUPER_SECRET_WECOM_999"
    plain_aes = "A" * 43
    fake_tool_calls = [
        {
            "id": "call_wecom_1",
            "type": "function",
            "function": {
                "name": "update_wecom_agent_config",
                "arguments": json.dumps(
                    {
                        "enabled": True,
                        "corp_id": "ww123456",
                        "corp_secret": plain_secret,
                        "encoding_aes_key": plain_aes,
                    }
                ),
            },
        }
    ]
    fake_cfg = MagicMock(
        enabled=True,
        available=True,
        auto_execute_medium=True,
        max_tool_steps=3,
        system_prompt_extra="",
        native_tools=True,
    )
    with patch.object(
        agent_runtime,
        "_call_llm_completion",
        return_value=("", fake_tool_calls, {}, False),
    ):
        out = agent_runtime._run_agent_loop(db_session, admin, sess, fake_cfg)

    assert len(out["new_approvals"]) == 1
    ap_id = out["new_approvals"][0]["id"]
    # API 返回给前端的参数已脱敏
    assert out["new_approvals"][0]["arguments"]["corp_secret"] == "***"
    assert out["new_approvals"][0]["risk_level"] == "high"

    # 数据库原始列：AgentMessage.tool_calls_json 与 AgentActionApproval.arguments_json 均不含明文
    raw_msg = db_session.query(AgentMessage).filter(AgentMessage.tool_calls_json.is_not(None)).first()
    assert raw_msg is not None
    assert plain_secret not in (raw_msg.tool_calls_json or "")
    assert plain_aes not in (raw_msg.tool_calls_json or "")

    raw_ap = db_session.get(AgentActionApproval, ap_id)
    assert raw_ap is not None
    assert is_encrypted(raw_ap.arguments_json)
    assert plain_secret not in (raw_ap.arguments_json or "")

    # m1: IM 渠道禁止批准 high 风险操作
    with pytest.raises(ApiError) as ei:
        agent_runtime.approve_action(db_session, admin, approval_id=ap_id, allow_high_risk=False)
    assert ei.value.http_status == 403
    assert ei.value.code == "AI_AGENT_HIGH_RISK_IM_FORBIDDEN"

    # Web 端允许批准：能准确解密出明文透传给工具，执行完毕后 arguments_json 覆写为脱敏明文
    received_args: dict = {}

    def _fake_exec(db, current, tool_name, args):
        received_args.update(args)
        return {"ok": True}

    with (
        patch.object(agent_runtime, "execute_tool", side_effect=_fake_exec),
        patch.object(agent_runtime, "load_agent_config", return_value=MagicMock(available=False)),
    ):
        agent_runtime.approve_action(db_session, admin, approval_id=ap_id, allow_high_risk=True)

    assert received_args["corp_secret"] == plain_secret
    db_session.refresh(raw_ap)
    assert not is_encrypted(raw_ap.arguments_json)
    assert plain_secret not in (raw_ap.arguments_json or "")
    assert json.loads(raw_ap.arguments_json)["corp_secret"] == "***"

    # 存量明文清洗幂等验证
    legacy_msg = AgentMessage(
        session_id=sess.id,
        role="assistant",
        content="",
        tool_calls_json=json.dumps(
            [{"id": "c_old", "type": "function", "function": {"name": "update_notification_config", "arguments": json.dumps({"TG_BOT_TOKEN": "OLD_TOKEN_XYZ"})}}]
        ),
    )
    legacy_ap = AgentActionApproval(
        session_id=sess.id,
        user_id=admin.user.id,
        tool_call_id="c_old",
        tool_name="update_notification_config",
        risk_level="high",
        title="old",
        summary="old",
        arguments_json=json.dumps({"TG_BOT_TOKEN": "OLD_TOKEN_XYZ"}),
        status="pending",
    )
    db_session.add_all([legacy_msg, legacy_ap])
    db_session.commit()

    clean_stats = agent_runtime.sanitize_legacy_agent_secrets(db_session)
    db_session.commit()
    assert clean_stats["messages_masked"] >= 1
    assert clean_stats["approvals_encrypted"] >= 1
    db_session.refresh(legacy_msg)
    db_session.refresh(legacy_ap)
    assert "OLD_TOKEN_XYZ" not in (legacy_msg.tool_calls_json or "")
    assert is_encrypted(legacy_ap.arguments_json)


def test_m1_im_format_hints_high_risk_web_only():
    text = im_agent_bridge.format_im_agent_reply(
        {
            "reply": "已暂停",
            "pending_approvals": [{"id": 12, "title": "配置企微", "risk_level": "high", "summary": "更新 Secret"}],
        },
        channel="wecom",
    )
    assert "Web 管理台" in text
    assert "同意 12" not in text


# ---------------------------------------------------------------------------
# m2 / m3 / m5 / m6: renumber + BackgroundJobManager + migrate-legacy + nginx + runner rollback
# ---------------------------------------------------------------------------


def test_m2_background_job_manager_marks_ok_false_as_failed():
    mgr = BackgroundJobManager(max_workers=2)
    try:
        snap = mgr.submit("test_m2", lambda ctx: {"ok": False, "error": "partial_boom"}, name="m2-fail")
        jid = snap["job_id"]
        for _ in range(100):
            cur = mgr.get("test_m2", jid)
            if cur and cur.get("finished"):
                break
            import time

            time.sleep(0.02)
        cur = mgr.get("test_m2", jid)
        assert cur is not None
        assert cur["status"] == "failed"
        assert "partial_boom" in str(cur.get("error") or "")
    finally:
        mgr.shutdown(wait_seconds=2.0)


def test_m3_migrate_legacy_all_failed_not_fake_ok(db_session, tmp_path: Path):
    acc = DriveAccount(name="189M3", drive_type="cloud189", enabled=True, cookie="c=1")
    db_session.add(acc)
    db_session.commit()
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            full_path="/cas/test/demo.mkv.cas",
            name="demo.mkv.cas",
            fid="f_cas",
            is_dir=False,
            size=300,
        )
    )
    db_session.commit()
    with (
        patch.object(native_cas, "has_playable_local_cas_manifest", return_value=False),
        patch.object(
            native_cas,
            "resolve_or_convert_legacy_cas_from_cloud",
            return_value={"ok": False, "format": "download_failed", "reason": "HTTP 502"},
        ),
    ):
        res = native_cas.migrate_legacy_casx_files(db_session, dry_run=False, limit=10)
    assert res["failed"] == 1
    assert res["converted"] == 0
    assert res["ok"] is False
    assert res["status"] == "failed"


def test_m5_nginx_default_does_not_log_presigned_location():
    default_conf = Path(__file__).resolve().parents[2] / "default"
    content = default_conf.read_text(encoding="utf-8")
    assert "$sent_http_location" not in content


def test_m6_runner_rolls_back_before_persisting_failed_status(db_session):
    src = MonitorSource(
        name="src_m6",
        source_type="account",
        account_name="acc_m6",
        dir_path="/watch",
        enabled=True,
    )
    db_session.add(src)
    db_session.commit()
    task = MonitorOrganizeTask(
        name="task_m6",
        source_id=src.id,
        target_root="/媒体库",
        mode="dry_run",
        enabled=True,
    )
    db_session.add(task)
    db_session.commit()

    def _boom_load(*args, **kwargs):
        # 故意触发唯一主键冲突把事务置为脏回滚状态后再抛异常
        db_session.execute(
            MonitorSource.__table__.insert().values(
                id=src.id,
                name="dup",
                source_type="account",
                account_name="x",
                dir_path="/w",
                enabled=True,
            )
        )

    with patch.object(organize_runner, "load_context", side_effect=_boom_load):
        run = organize_runner.run_task(db_session, task, mode="dry_run")
        db_session.commit()

    assert run.status == "failed"
    assert run.finished_at is not None
    assert "运行异常" in (run.message or "")


# ---------------------------------------------------------------------------
# New Features (v2.39.8): 监控整理自定义规则 + 追剧/监控整理同步 + HDR/SDR/DV 多版本识别
# ---------------------------------------------------------------------------


def test_feat_media_tags_separates_hdr_sdr_dv_and_mp_aliases():
    from app.services.media_tags import extract_media_tags
    from app.services.monitor_organize import naming

    dv_hdr = extract_media_tags("Dune.Part.Two.2024.2160p.WEB-DL.DV.HDR.60fps.H265.DDP5.1.Atmos-HHWEB.mkv")
    sdr = extract_media_tags("Dune.Part.Two.2024.2160p.WEB-DL.SDR.H265.AAC-FRDS.mkv")
    assert dv_hdr["screen_size"] == "2160p"
    assert dv_hdr["videoFormat"] == "2160p"
    assert dv_hdr["hdr"] == "DV.HDR"
    assert dv_hdr["fps"] == "60fps"
    assert dv_hdr["video_codec"] == "H265"
    assert dv_hdr["audio_codec"] == "DDP.Atmos"
    assert dv_hdr["release_group"] == "HHWEB"
    assert sdr["hdr"] == "SDR"
    assert dv_hdr["media_tags"] != sdr["media_tags"]

    # 监控整理模板使用 AI/MoviePilot 别名 + 含未知占位符时不再 KeyError 报废，HDR/SDR 彻底分开
    tpl = naming.NamingTemplates(
        movie_file="{title_dot}.{year}.{videoFormat}.{hdr}.{fps}.{videoCodec}.{unknown_tag}{ext}",
    )
    p_dv = naming.build_name_plan(
        media_type="movie",
        title="沙丘2",
        year=2024,
        ext=".mkv",
        templates=tpl,
        origin_name="Dune.Part.Two.2024.2160p.WEB-DL.DV.HDR.60fps.H265.DDP5.1.Atmos-HHWEB.mkv",
    )
    p_sdr = naming.build_name_plan(
        media_type="movie",
        title="沙丘2",
        year=2024,
        ext=".mkv",
        templates=tpl,
        origin_name="Dune.Part.Two.2024.2160p.WEB-DL.SDR.H265.AAC-FRDS.mkv",
    )
    assert p_dv.file_name == "沙丘2.2024.2160p.DV.HDR.60fps.H265.mkv"
    assert p_sdr.file_name == "沙丘2.2024.2160p.SDR.H265.mkv"
    assert p_dv.file_name != p_sdr.file_name


def test_feat_monitor_organize_uses_custom_magic_regex_rule():
    from app.services.monitor_organize import naming

    custom_map = {
        "$MY_HDR_RULE": {
            "pattern": r".*\.(mp4|mkv)$",
            "replace": r"{TASKNAME}.{SXX}E{E}.{RES}.{HDR}.{VCODEC}.{EXT}",
        }
    }
    tpl = naming.NamingTemplates(tv_file="$MY_HDR_RULE")
    plan = naming.build_name_plan(
        media_type="tv",
        title="庆余年",
        year=2024,
        season=2,
        episode=5,
        ext=".mkv",
        category="国产剧",
        templates=tpl,
        origin_name="庆余年.S02E05.2160p.DV.HDR10+.H265.mkv",
        magic_regex_map=custom_map,
    )
    assert plan.folder_name == "庆余年 (2024)"
    assert plan.season_folder == "Season 02"
    assert plan.file_name == "庆余年.S02E05.2160p.DV.HDR10+.H265.mkv"


def test_feat_magic_rename_auto_media_tags_and_variety_slot():
    from app.extensions.runtime.magic_rename import MagicRename

    mr = MagicRename()
    mr.set_taskname("三体")
    p1, r1 = mr.magic_regex_conv("$AUTO_MEDIA_TAGS", "")
    out_dv = mr.sub(p1, r1, "Three.Body.S01E03.4K.WEB-DL.DV.HDR.60fps.HEVC.Atmos.mkv")
    out_sdr = mr.sub(p1, r1, "Three.Body.S01E03.4K.WEB-DL.SDR.HEVC.mkv")
    assert "DV.HDR" in out_dv and "60fps" in out_dv and "2160p" in out_dv
    assert "SDR" in out_sdr and ".." not in out_sdr
    assert out_dv != out_sdr

    mr2 = MagicRename()
    mr2.set_taskname("披荆斩棘")
    p2, r2 = mr2.magic_regex_conv("$VARIETY_SLOT", "")
    out_up = mr2.sub(p2, r2, "披荆斩棘 第3期上 4K.mp4")
    out_extra = mr2.sub(p2, r2, "披荆斩棘 第3期加更版 4K.mp4")
    assert "S01E0301" in out_up
    assert "S01E0340" in out_extra


def test_feat_drama_syncs_variety_slot_and_extra_policy():
    from app.extensions.runtime.guessit_fallback import check_variety_extra_excluded, guessit_media_target

    # 1) slot 槽位编号同步监控整理：第3期上 → S01E0301，第3期加更版 → S01E0340
    t_up = guessit_media_target(
        "歌手2025 第3期上 2160p HDR H265.mkv",
        media_type="tv",
        tmdb_title="歌手2025",
        tv_rename_template="{title}.S{season}E{episode}.{media_tags}{ext}",
        variety_episode_mode="slot",
        variety_extra_policy="same_season",
    )
    assert t_up is not None
    assert "S01E0301" in t_up
    assert "2160p" in t_up and "HDR" in t_up

    # 2) season00 策略：加更版自动归入 S00
    t_s00 = guessit_media_target(
        "歌手2025 第3期加更版 1080p.mp4",
        media_type="tv",
        tmdb_title="歌手2025",
        variety_episode_mode="slot",
        variety_extra_policy="season00",
    )
    assert t_s00 is not None
    assert "S00E0340" in t_s00

    # 3) exclude 策略：命中加更/纯享直接拦截排除
    ex_hit, ex_kw = check_variety_extra_excluded("歌手2025 第3期加更版 1080p.mp4", variety_extra_policy="exclude")
    assert ex_hit is True and "加更" in ex_kw
    ex_main, _ = check_variety_extra_excluded("歌手2025 第3期上 1080p.mp4", variety_extra_policy="exclude")
    assert ex_main is False
