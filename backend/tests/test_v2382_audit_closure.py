"""v2.38.2 全量审计收口单测：覆盖 5 P1 + 7 P2 + P3 关键修复点。"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core import net_safety, outbound
from app.core.errors import ApiError
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services import backup_restore, dl2_redirect, dl302_settings, proxy_image_cache, webpush
from app.services.notifications import legacy_notify
from app.services.notifications import settings as notify_settings
from app.services.workflows import engine as wf_engine


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    sess = SessionLocal()
    try:
        yield sess
    finally:
        sess.close()
        engine.dispose()


def _make_acc(db, name: str, *, drive_type: str = "115", priority: int = 100, is_default: bool = False, weight: int = 100) -> DriveAccount:
    acc = DriveAccount(
        name=name,
        drive_type=drive_type,
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "dl2_weight": weight}),
        enabled=True,
        is_default=is_default,
        priority=priority,
        runtime_status="active",
    )
    db.add(acc)
    db.flush()
    return acc


def test_p1_1_and_p1_2_dl2_failover_actual_cache_key_and_hot_link_affinity(db_session):
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_account_router.reset()
    dl302_settings.update_dl302_setting(
        db_session,
        payload={"dl2_route_strategy": "weighted_rr", "dl2_prefer_cached_account": True},
    )
    a1 = _make_acc(db_session, "115-主号", priority=1, is_default=True, weight=50)
    a2 = _make_acc(db_session, "115-副号", priority=2, weight=50)
    db_session.commit()

    resolve_calls: list[int] = []

    def fake_resolve(db, acc, drive_key, clean_path, **kwargs):
        resolve_calls.append(int(acc.id))
        if int(acc.id) == a1.id:
            raise dl2_redirect.Dl2UpstreamError("HTTP 429 Too Many Requests")
        return dl2_redirect.DirectLink(
            url=f"https://cdn.example.com/a{acc.id}/movie.mkv",
            fid="fid-a2",
            size=1024,
            resolve_ms=25.0,
            hop_ms=0.0,
            account_id=int(acc.id),
            account_name=acc.name,
            mode="redirect",
        )

    with patch.object(dl2_redirect, "_resolve_drive_link", side_effect=fake_resolve):
        # 1) 首次冷解析：a1 429 失败 -> Failover 到 a2 成功，并写入 a2 的实际 cache_key
        link1, st1, _, _ = dl2_redirect.resolve_for_redirect(db_session, "115", "movies/demo.mkv", user_agent="Infuse")
        assert link1.account_id == a2.id
        assert st1 == "miss"
        assert resolve_calls == [a1.id, a2.id]

        # 2) P1-2: 后续 HEAD + 多段 Range 必须直接命中热缓存（不推进 SWRR、不再冷解析）
        for is_head in (True, False, False):
            link_hit, st_hit, _, _ = dl2_redirect.resolve_for_redirect(
                db_session, "115", "movies/demo.mkv", user_agent="Infuse", is_head=is_head
            )
            assert link_hit.account_id == a2.id
            assert st_hit == "hit"
        assert len(resolve_calls) == 2

        # 3) P1-1: evict_account_path(a2.id, ...) 必须真正清除 Failover 写入的缓存键
        removed = dl2_redirect.dl2_link_cache.evict_account_path(a2.id, "movies/demo.mkv")
        assert removed >= 1


def test_p1_5_notification_url_case_insensitive_ssrf_and_send_time_block(db_session):
    with pytest.raises(ApiError):
        notify_settings.update_notification_setting(
            db_session,
            config={"GOTIFY_URL": "HTTP://169.254.169.254/latest/meta-data"},
        )

    old_cfg = dict(legacy_notify.push_config)
    try:
        legacy_notify.push_config["GOTIFY_URL"] = "http://169.254.169.254"
        legacy_notify.push_config["GOTIFY_TOKEN"] = "tok"
        res = legacy_notify.gotify("t", "c")
        assert res["ok"] is False
        assert "不安全" in str(res["error"])
    finally:
        legacy_notify.push_config.clear()
        legacy_notify.push_config.update(old_cfg)


def test_p2_1_fake_ip_dns_allowed_for_domain_but_literal_and_http_blocked(db_session):
    # 模拟 Clash/Mihomo 透明代理把公网域名解析为 198.18.0.10 (Fake-IP)
    fake_addrinfo = [(2, 1, 6, "", ("198.18.0.10", 443))]
    with patch("socket.getaddrinfo", return_value=fake_addrinfo):
        out = net_safety.validate_outbound_url(
            "https://fcm.googleapis.com/fcm/send/abc",
            allow_private_networks=False,
            allow_loopback=False,
            resolve_dns=True,
        )
        assert out.startswith("https://fcm.googleapis.com/")

    # 字面 IP 198.18.0.10 在 allow_private_networks=False 下仍必须拒绝
    with pytest.raises(ValueError):
        net_safety.validate_outbound_url(
            "https://198.18.0.10/fcm/send/abc",
            allow_private_networks=False,
            allow_loopback=False,
            resolve_dns=True,
        )

    # Web Push 必须强制 https://
    with pytest.raises(ApiError):
        webpush.subscribe_push(
            db_session,
            endpoint="http://fcm.googleapis.com/fcm/send/abc",
            p256dh="k1",
            auth="k2",
        )


def test_p2_2_backup_snapshot_scrubs_authorization():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE drive_accounts (id INTEGER PRIMARY KEY, cookie TEXT, config_json TEXT)")
    conn.execute(
        "INSERT INTO drive_accounts (id, cookie, config_json) VALUES (1, 'c=1', ?)",
        (json.dumps({"authorization": "Basic secret123", "lsdir_cache_path": "/媒体库", "dl2_weight": 80}),),
    )
    backup_restore._scrub_sqlite_snapshot_secrets(conn)
    cookie, raw_cfg = conn.execute("SELECT cookie, config_json FROM drive_accounts WHERE id = 1").fetchone()
    cfg = json.loads(raw_cfg)
    assert cookie == ""
    assert "authorization" not in cfg
    assert cfg["lsdir_cache_path"] == "/媒体库"
    assert cfg["dl2_weight"] == 80
    conn.close()


def test_p2_3_outbound_proxy_masks_embedded_credentials():
    masked = outbound.mask_outbound_proxy_config(
        {"enabled": True, "url": "socks5://alice:s3cr3tPass@127.0.0.1:1080", "username": "", "password": ""}
    )
    assert "s3cr3tPass" not in masked["url"]
    assert "***@" in masked["url"]
    assert masked["has_password"] is True
    assert "s3cr3tPass" not in net_safety.mask_secrets("ProxyError socks5://alice:s3cr3tPass@10.0.0.1:7890 failed")


def test_p3_1_workflow_conflicts_multi_step_and_plan_mode(db_session):
    src_poll = MonitorSource(name="源A", source_type="account", account_name="a", dir_path="/a", poll_seconds=300, enabled=True)
    src_idle = MonitorSource(name="源B", source_type="account", account_name="a", dir_path="/b", poll_seconds=0, enabled=True)
    src_poll2 = MonitorSource(name="源C", source_type="account", account_name="a", dir_path="/c", poll_seconds=600, enabled=True)
    db_session.add_all([src_poll, src_idle, src_poll2])
    db_session.flush()

    t1 = MonitorOrganizeTask(name="任务A", source_id=src_poll.id, target_root="/out", mode="apply", post_actions_json='["strm"]', enabled=True)
    t2 = MonitorOrganizeTask(name="任务B", source_id=src_idle.id, target_root="/out", mode="apply", post_actions_json='["strm"]', enabled=True)
    t3 = MonitorOrganizeTask(name="任务C", source_id=src_poll2.id, target_root="/out", mode="apply", post_actions_json='["strm"]', enabled=True)
    db_session.add_all([t1, t2, t3])
    db_session.commit()

    # 1) 多步骤 cron：第 1 步含 [t1, t2]（仅 t1 在 affected_tasks），第 2 步含 [t3] 不被漏报；且 plan 模式不误报 post_actions_duplicate
    conflicts = wf_engine.detect_workflow_conflicts(
        db_session,
        enabled=True,
        trigger_type="cron",
        crontab="0 */2 * * *",
        steps=[
            {"module": "monitor_organize", "enabled": True, "config": {"task_ids": [t1.id, t2.id], "mode": "plan"}},
            {"module": "monitor_organize", "enabled": True, "config": {"task_ids": [t3.id], "mode": "plan"}},
            {"module": "strm_generate", "enabled": True, "config": {}},
        ],
    )
    poll_conflicts = [c for c in conflicts if c["code"] == "monitor_poll_overlap"]
    assert len(poll_conflicts) == 2
    assert poll_conflicts[0]["affected_tasks"] == ["任务A"]
    assert poll_conflicts[1]["affected_tasks"] == ["任务C"]
    assert not any(c["code"] == "post_actions_duplicate" for c in conflicts)


def test_p3_4_proxy_image_rejects_svg():
    assert proxy_image_cache._is_image_content_type("image/jpeg") is True
    assert proxy_image_cache._is_image_content_type("image/webp; charset=utf-8") is True
    assert proxy_image_cache._is_image_content_type("image/svg+xml") is False
    assert proxy_image_cache._is_image_content_type("text/html") is False
