"""v2.38.0 全量安全与稳定性审计修复回归测试（P0 / P1 / P2 / P3 全覆盖）。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.permissions import AUDIT_READ, SUBREQ_READ, SUBREQ_WRITE, TASK_READ, TASK_RUN, TASK_WRITE
from app.models.ai_agent import AgentActionApproval, AgentSession
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.strm_scrape import StrmScrapeItem
from app.models.system_config import SystemConfig
from app.models.task import Task
from app.models.user import User


def test_p0_1_wecom_whitelist_default_deny_and_im_approval_session_isolation(db_session):
    from app.services import im_agent_bridge, wecom_agent
    from app.services.ai_agent import approve_action, reject_action

    aes_key_43 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefg"
    corp_id = "ww_p0_corp"
    cb_token = "tok_p0_wecom"
    wecom_agent.save_wecom_agent_config(
        db_session,
        {
            "enabled": True,
            "corp_id": corp_id,
            "corp_secret": "sec_123",
            "agent_id": "1000002",
            "token": cb_token,
            "encoding_aes_key": aes_key_43,
            "allowed_users": [],
            "allow_all_users": False,
        },
    )
    db_session.commit()

    ts, nonce = "1733100001", "n1"
    inner_xml = (
        f"<xml><ToUserName><![CDATA[{corp_id}]]></ToUserName>"
        "<FromUserName><![CDATA[random_employee]]></FromUserName>"
        "<CreateTime>1733100001</CreateTime><MsgType><![CDATA[text]]></MsgType>"
        "<Content><![CDATA[hello]]></Content><MsgId>msg_p0_1</MsgId></xml>"
    )
    enc = wecom_agent.encrypt_wecom_message(aes_key_43, corp_id, inner_xml)
    sig = wecom_agent.compute_wecom_signature(cb_token, ts, nonce, enc)
    body = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>"
    res = wecom_agent.handle_wecom_callback_post(
        db_session, msg_signature=sig, timestamp=ts, nonce=nonce, body_xml=body, sync_for_test=True
    )
    assert res["action"] == "forbidden_user"

    # IM approval must enforce session ownership
    user = db_session.query(User).first()
    if user is None:
        user = User(username="p0_admin", email="p0_admin@local.test", hashed_password="x", is_active=True)
        db_session.add(user)
        db_session.flush()
    cur = CurrentUser(user=user, roles=["admin"], permissions={TASK_READ, TASK_WRITE, TASK_RUN, SUBREQ_WRITE})

    web_sess = AgentSession(user_id=int(user.id), title="Web Admin Session")
    db_session.add(web_sess)
    db_session.flush()
    ap = AgentActionApproval(
        session_id=int(web_sess.id),
        user_id=int(user.id),
        tool_name="run_workflow_now",
        tool_call_id="call_p0_1",
        risk_level="medium",
        title="Web Approval",
        summary="Web only",
        arguments_json="{}",
        status="pending",
    )
    db_session.add(ap)
    db_session.commit()

    # Create a separate IM session for wecom:alice and attempt cross-session approval
    im_sid = im_agent_bridge.get_or_create_im_session(db_session, cur, channel="wecom", peer_id="alice")
    assert im_sid != int(web_sess.id)

    with pytest.raises(ApiError) as exc_info:
        approve_action(db_session, cur, approval_id=int(ap.id), expected_session_id=im_sid)
    assert exc_info.value.code == "AI_AGENT_APPROVAL_NOT_FOUND"

    with pytest.raises(ApiError) as rej_info:
        reject_action(db_session, cur, approval_id=int(ap.id), expected_session_id=im_sid)
    assert rej_info.value.code == "AI_AGENT_APPROVAL_NOT_FOUND"

    im_res = im_agent_bridge.decide_im_agent_approval(
        db_session, channel="wecom", peer_id="alice", approval_id=int(ap.id), approve=True
    )
    assert im_res["ok"] is False
    assert im_res["error_code"] == "AI_AGENT_APPROVAL_NOT_FOUND"


def test_p0_2_cross_module_real_signatures(db_session, monkeypatch):
    from app.services import offline_downloads
    from app.services.ai_agent import tools as agent_tools
    from app.services.monitor_organize import runner as mo_runner

    # 1) ai_agent run_monitor_organize_task passes mode="dry_run" (not "plan")
    src = MonitorSource(name="p02_src", source_type="local", account_name="", dir_path="/tmp/p02", enabled=True)
    db_session.add(src)
    db_session.flush()
    ot = MonitorOrganizeTask(
        name="p02_org",
        source_id=int(src.id),
        target_root="/媒体库",
        mode="dry_run",
        action_type="move",
        media_type="auto",
        enabled=True,
    )
    db_session.add(ot)
    db_session.commit()

    seen_modes: list[str] = []

    def _fake_mo_run(db, task_obj, *, mode=None, trigger="manual", **_kw):
        assert isinstance(task_obj, MonitorOrganizeTask)
        seen_modes.append(str(mode or ""))
        return SimpleNamespace(id=99, status="success", summary="ok", planned_count=1, applied_count=0, needs_confirm_count=0, error_message=None)

    monkeypatch.setattr(mo_runner, "run_task", _fake_mo_run)
    u = User(username="p02_u", email="p02_u@local.test", hashed_password="x", is_active=True)
    db_session.add(u)
    db_session.flush()
    cur = CurrentUser(user=u, roles=["admin"], permissions={TASK_READ, TASK_WRITE})
    out = agent_tools._tool_run_monitor_organize_task(db_session, cur, {"task_id": int(ot.id), "dry_run": True})
    assert out["ok"] is True
    assert seen_modes == ["dry_run"]
    assert out["mode"] == "dry_run"

    # 2) offline_downloads passes MonitorOrganizeTask object and returns triggered=False when none succeed
    off_src = MonitorSource(name="off_src", source_type="account", account_name="acc115", dir_path="/离线下载", enabled=True)
    db_session.add(off_src)
    db_session.flush()
    off_ot = MonitorOrganizeTask(
        name="off_org",
        source_id=int(off_src.id),
        target_root="/媒体库",
        mode="apply",
        action_type="move",
        media_type="auto",
        enabled=True,
    )
    db_session.add(off_ot)
    task = Task(task_uid="off_uid_p02", taskname="OffDemo", shareurl="magnet:?xt=urn:btih:1234567890abcdef1234567890abcdef12345678", savepath="/离线下载", task_type="offline", enabled=True)
    db_session.add(task)
    db_session.commit()

    handoff = offline_downloads._trigger_linked_organize_for_offline(db_session, task, "acc115")
    assert handoff["triggered"] is True
    assert int(off_ot.id) in handoff["organize_task_ids"]

    monkeypatch.setattr(mo_runner, "run_task", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    handoff_fail = offline_downloads._trigger_linked_organize_for_offline(db_session, task, "acc115")
    assert handoff_fail["triggered"] is False

    # 3) ai_agent scrape_strm_nfo reads it.rel_path cleanly
    db_session.add(StrmScrapeItem(rel_path="电影/Demo (2025)/Demo.strm", file_name="Demo.strm", dir_rel="电影/Demo (2025)", title="Demo", media_type="movie", status="pending", has_nfo=False))
    db_session.commit()
    scrape_out = agent_tools._tool_scrape_strm_nfo(db_session, cur, {"action": "status"})
    assert scrape_out["ok"] is True
    assert scrape_out["sample_items"][0]["rel_path"] == "电影/Demo (2025)/Demo.strm"
    assert scrape_out["sample_items"][0]["strm_path"] == "电影/Demo (2025)/Demo.strm"


def test_p0_3_config_export_redaction_and_sqlite_scrub(db_session, tmp_path):
    from app.services import backup_restore

    db_session.add(SystemConfig(config_key="ai_agent_settings", config_json=json.dumps({"provider": "openai", "api_key": "sk-secret-999"})))
    db_session.add(SystemConfig(config_key="outbound_proxy", config_json=json.dumps({"enabled": True, "url": "http://alice:superpass@1.2.3.4:7890"})))
    db_session.add(SystemConfig(config_key="emby_webhook", config_json=json.dumps({"enabled": True, "token": "emby_tok_xyz"})))
    db_session.add(SystemConfig(config_key="webpush_vapid", config_json=json.dumps({"public_key": "pub", "private_key_pem": "PEM_SECRET"})))
    db_session.add(ExternalMediaTarget(name="t1", kind="emby", url="http://192.168.1.2:8096", token="emby_real_token", enabled=True))
    db_session.commit()

    exported = backup_restore.export_declarative_config(db_session, include_secrets=False)
    blob = json.dumps(exported, ensure_ascii=False)
    assert "sk-secret-999" not in blob
    assert "superpass" not in blob
    assert "emby_tok_xyz" not in blob
    assert "PEM_SECRET" not in blob
    assert "emby_real_token" not in blob

    # SQLite snapshot scrub clears external_media_targets, users, refresh_tokens, system_configs
    snap_db = tmp_path / "snap.sqlite3"
    conn = sqlite3.connect(str(snap_db))
    conn.execute("CREATE TABLE external_media_targets (id INTEGER PRIMARY KEY, token TEXT, password TEXT, secret TEXT, api_key TEXT)")
    conn.execute("INSERT INTO external_media_targets VALUES (1, 't1', 'p1', 's1', 'k1')")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, hashed_password TEXT)")
    conn.execute("INSERT INTO users VALUES (1, '$2b$12$secret_hash')")
    conn.execute("CREATE TABLE refresh_tokens (id INTEGER PRIMARY KEY, token_hash TEXT)")
    conn.execute("INSERT INTO refresh_tokens VALUES (1, 'tok_hash')")
    conn.execute("CREATE TABLE system_configs (id INTEGER PRIMARY KEY, config_key TEXT, config_json TEXT)")
    conn.execute("INSERT INTO system_configs VALUES (1, 'ai_agent_settings', '{\"api_key\":\"sk-live\"}')")
    conn.commit()

    backup_restore._scrub_sqlite_snapshot_secrets(conn)
    assert conn.execute("SELECT token, password, secret, api_key FROM external_media_targets").fetchone() == ("", "", "", "")
    assert conn.execute("SELECT hashed_password FROM users").fetchone() == ("",)
    assert conn.execute("SELECT COUNT(*) FROM refresh_tokens").fetchone()[0] == 0
    sc_val = conn.execute("SELECT config_json FROM system_configs").fetchone()[0]
    assert "sk-live" not in sc_val
    conn.close()


def test_p1_1_has_perm_fail_closed_and_p1_5_115_recycle_and_p1_8_guessit():
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.extensions.runtime import guessit_fallback
    from app.services.ai_agent.tools import has_tool_permission

    empty_cur = CurrentUser(user=SimpleNamespace(id=1), roles=[], permissions=set())
    assert has_tool_permission(empty_cur, TASK_WRITE) is False
    assert has_tool_permission(empty_cur, None) is True
    assert Cloud115Adapter.supports_recycle_clean is True
    assert len(guessit_fallback._RE_STRICT_KNOWN_EP_RULES) == len(guessit_fallback._DEFAULT_STRICT_KNOWN_EP_PATTERNS)


def test_p1_6_dl2_stream_proxy_refresh_and_cursor_206_guard(monkeypatch):
    from app.services import dl2_stream_proxy

    dl2_stream_proxy.range_block_cache.clear()
    payload = b"0123456789abcdef" * (256 * 1024)  # 4 MiB
    monkeypatch.setattr(dl2_stream_proxy, "get_proxy_window_bytes", lambda: 2 * 1024 * 1024)

    calls = {"n": 0, "auth_err": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        # Segment 1 returns 206, Segment 2 erroneously returns 200 OK (CDN ignoring Range)
        rng = request.headers.get("range", "")
        if rng == "bytes=0-2097151":
            return httpx.Response(
                206,
                content=payload[: 2 * 1024 * 1024],
                headers={"Content-Range": f"bytes 0-2097151/{len(payload)}", "Content-Length": str(2 * 1024 * 1024)},
            )
        return httpx.Response(200, content=payload[:1024])

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(dl2_stream_proxy, "_get_async_client", lambda: mock_client)

    mini = FastAPI()

    @mini.get("/stream")
    async def _stream(request: Request):
        return await dl2_stream_proxy.proxy_stream_response(
            request,
            drive_key="quark",
            clean_path="a/b.mkv",
            fid="",
            account_id=8,
            upstream_url="https://cdn.example/v.mkv",
            upstream_headers=(),
            extra_headers={},
            is_head=False,
            on_auth_error=lambda: calls.__setitem__("auth_err", calls["auth_err"] + 1),
        )

    c = TestClient(mini)
    r = c.get("/stream", headers={"Range": "bytes=0-"})
    # Must NOT splice offset-0 bytes after 2 MiB when segment 2 returns 200 OK
    assert len(r.content) == 2 * 1024 * 1024


def test_p2_and_p3_emby_drift_csv_escape_and_bigint_size(db_session):
    from app.services import emby_drift, library_health
    from app.services.notifications.sender import _mask_notify_urls

    # P1-4 path token masking
    masked = _mask_notify_urls("https://api.telegram.org/bot123456:ABC_SECRET_TOKEN/sendMessage?token=xyz")
    assert "ABC_SECRET_TOKEN" not in masked
    assert "xyz" not in masked

    # P1-7 BigInteger > 2 GiB
    src = MonitorSource(name="big_src", source_type="local", account_name="", dir_path="/tmp/big", enabled=True)
    db_session.add(src)
    db_session.flush()
    rec = MonitorFileRecord(
        source_id=int(src.id),
        fid="big_fid_1",
        name="Movie.4K.mkv",
        rel_path="Movie.4K.mkv",
        parent_rel="",
        size=5_000_000_000,
    )
    db_session.add(rec)
    db_session.commit()
    assert db_session.get(MonitorFileRecord, int(rec.id)).size == 5_000_000_000

    # P2-5 emby_drift reports ok=False when target is misconfigured
    db_session.add(ExternalMediaTarget(name="broken_emby", kind="emby", url="", token="", enabled=True))
    db_session.commit()
    rep = emby_drift.build_emby_drift_report(db_session)
    assert rep["ok"] is False

    # P3-3 CSV formula injection escaping
    with patch.object(
        library_health,
        "_LATEST_FULL_REPORT",
        {"items": {"duplicate": [{"account_name": "=CMD|'/C calc'!A0", "path": "+evil.mkv", "size": 100, "detail": "@formula"}]}},
    ):
        csv_text, _ = library_health.export_library_health_csv(db_session)
        assert "'=CMD" in csv_text
        assert "'+evil.mkv" in csv_text
        assert "'@formula" in csv_text
