"""v2.18.0 全量回归测试：R2-112 / T5 / T6 / T7 / T8 / T9 / T10 / T11 / T12。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.router import api_router
from app.api.routes.tasks import _derive_is_ended
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.core.security import create_access_token, decode_access_token
from app.core.settings import settings
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.operation_log import OperationLog
from app.models.push_subscription import PushSubscription
from app.models.task import Task
from app.models.sync_task import SyncTask
from app.models.tmdb_media_cache import TMDBMediaCache
from app.services import playback_records, webpush
from app.services.notifications import sender
from app.services.selfcheck import get_selfcheck_job, render_selfcheck_markdown, start_selfcheck_job


def _make_client(db_session) -> TestClient:
    all_perms = {code for code, _desc in PERMISSIONS_SEED}
    fake_user = CurrentUser(
        user=SimpleNamespace(id=1, username="v218_admin", is_active=True),
        roles=["admin"],
        permissions=all_perms,
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        yield db_session

    def _override_user():
        return fake_user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


# ---------------------------------------------------------------------------
# R2-112: 电影完结判定与集数语义
# ---------------------------------------------------------------------------
def test_r2112_derive_is_ended_matrix():
    assert _derive_is_ended("movie", "Released") is True
    assert _derive_is_ended("movie", "Post Production") is False
    assert _derive_is_ended("movie", "In Production") is False
    assert _derive_is_ended("movie", "Planned") is False
    assert _derive_is_ended("movie", "Rumored") is False
    assert _derive_is_ended("tv", "Ended") is True
    assert _derive_is_ended("tv", "Canceled") is True
    assert _derive_is_ended("tv", "Returning Series") is False
    assert _derive_is_ended("movie", None) is None
    assert _derive_is_ended(None, "Released") is None


def test_r2112_movie_ended_and_post_production_and_tv_progress(db_session):
    acc = DriveAccount(name="acc115", drive_type="115", cookie="", enabled=True, runtime_status="active", config_json="{}")
    db_session.add(acc)
    db_session.flush()

    db_session.add_all(
        [
            TMDBMediaCache(
                media_type="movie",
                tmdb_id=1001,
                status="Released",
                payload_json=json.dumps({"id": 1001, "title": "末世行者", "status": "Released"}),
            ),
            TMDBMediaCache(
                media_type="movie",
                tmdb_id=1002,
                status="Post Production",
                payload_json=json.dumps({"id": 1002, "title": "待映电影", "status": "Post Production"}),
            ),
            TMDBMediaCache(
                media_type="tv",
                tmdb_id=2001,
                status="Returning Series",
                payload_json=json.dumps(
                    {
                        "id": 2001,
                        "name": "后会友期",
                        "status": "Returning Series",
                        "number_of_episodes": 12,
                        "last_episode_to_air": {"season_number": 1, "episode_number": 12},
                        "seasons": [{"season_number": 1, "episode_count": 12}],
                    }
                ),
            ),
        ]
    )

    t_movie = Task(
        task_uid="uid-movie-rel",
        task_type="drama",
        taskname="末世行者",
        shareurl="https://115cdn.com/s/swmovie01",
        savepath="/媒体库/电影/末世行者",
        account_name="acc115",
        tmdb_id=1001,
        tmdb_media_type="movie",
        enabled=True,
    )
    t_upcoming = Task(
        task_uid="uid-movie-post",
        task_type="drama",
        taskname="待映电影",
        shareurl="https://115cdn.com/s/swmovie02",
        savepath="/媒体库/电影/待映电影",
        account_name="acc115",
        tmdb_id=1002,
        tmdb_media_type="movie",
        enabled=True,
    )
    t_tv = Task(
        task_uid="uid-tv-run",
        task_type="drama",
        taskname="后会友期",
        shareurl="https://115cdn.com/s/swtv0001",
        savepath="/媒体库/综艺/后会友期",
        account_name="acc115",
        tmdb_id=2001,
        tmdb_media_type="tv",
        enabled=True,
    )
    db_session.add_all([t_movie, t_upcoming, t_tv])
    db_session.flush()

    # 电影目录 3 个视频文件（正片 + 花絮）
    for i in range(1, 4):
        db_session.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                fid=f"f-m-{i}",
                parent_fid="0",
                name=f"末世行者.part{i}.mkv",
                full_path=f"/媒体库/电影/末世行者/末世行者.part{i}.mkv",
                is_dir=False,
                size=1024 * 1024 * 100,
            )
        )
    # 电视剧目录 7 集
    for ep in range(1, 8):
        db_session.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                fid=f"f-tv-{ep}",
                parent_fid="0",
                name=f"后会友期.S01E{ep:02d}.mp4",
                full_path=f"/媒体库/综艺/后会友期/后会友期.S01E{ep:02d}.mp4",
                is_dir=False,
                size=1024 * 1024 * 200,
            )
        )
    db_session.commit()

    client = _make_client(db_session)
    # 1) GET /api/tasks
    r_tasks = client.get("/api/tasks")
    assert r_tasks.status_code == 200, r_tasks.text
    by_uid = {x["task_uid"]: x for x in r_tasks.json()}
    assert by_uid["uid-movie-rel"]["tmdb_is_ended"] is True
    assert by_uid["uid-movie-post"]["tmdb_is_ended"] is False
    assert by_uid["uid-tv-run"]["tmdb_is_ended"] is False

    # 2) GET /api/tasks/progress-summary
    r_prog = client.get("/api/tasks/progress-summary")
    assert r_prog.status_code == 200, r_prog.text
    body = r_prog.json()
    p_by_uid = {x["task_uid"]: x for x in body["items"]}
    assert p_by_uid["uid-movie-rel"]["is_ended"] is True
    assert p_by_uid["uid-movie-rel"]["media_type"] == "movie"
    assert p_by_uid["uid-movie-rel"]["saved_episodes"] == 0
    assert p_by_uid["uid-movie-rel"]["saved_files_count"] == 3
    assert p_by_uid["uid-movie-rel"]["progress_percent"] is None

    assert p_by_uid["uid-movie-post"]["is_ended"] is False
    assert p_by_uid["uid-tv-run"]["is_ended"] is False
    assert p_by_uid["uid-tv-run"]["is_series"] is True
    assert p_by_uid["uid-tv-run"]["saved_episodes"] == 7
    assert p_by_uid["uid-tv-run"]["missing_episodes"] == [8, 9, 10, 11, 12]
    assert body["summary"]["ended"] == 1
    assert body["summary"]["active"] == 2


# ---------------------------------------------------------------------------
# T10: 5 个内置官方模板 + 只读保护 + 实例化
# ---------------------------------------------------------------------------
def test_t10_builtin_templates_seed_instantiate_and_readonly(db_session):
    client = _make_client(db_session)
    r_list = client.get("/api/templates", params={"builtin": "true"})
    assert r_list.status_code == 200, r_list.text
    items = r_list.json()
    assert len(items) == 5
    assert all(x["is_builtin"] is True for x in items)
    names = {x["name"] for x in items}
    assert {"电影单片", "剧集追更", "综艺", "离线磁力（115）", "本地目录入库"} == names

    # 一键实例化「剧集追更」
    r_inst = client.post("/api/templates/builtin-drama-follow/instantiate", json={"count": 1, "enable": False})
    assert r_inst.status_code == 200, r_inst.text
    inst_data = r_inst.json()
    assert inst_data["ok"] is True
    assert len(inst_data["created"]) == 1
    task_id = inst_data["created"][0]["task_id"]
    task_row = db_session.get(Task, task_id)
    assert task_row is not None
    assert task_row.enabled is False
    extra = json.loads(task_row.extra_json or "{}")
    assert extra.get("auto_search", {}).get("enabled") is True

    # oplog(module=template) 已记录
    op_row = db_session.scalars(select(OperationLog).where(OperationLog.module == "template")).first()
    assert op_row is not None

    # 内置模板 DELETE 必须返回 400
    r_del = client.delete("/api/templates/builtin-drama-follow")
    assert r_del.status_code == 400, r_del.text
    assert r_del.json()["code"] == "TEMPLATE_BUILTIN_READONLY"


# ---------------------------------------------------------------------------
# T5: 一键自检（账号 cookie 损坏检出 fail + Markdown 报告）
# ---------------------------------------------------------------------------
def test_t5_selfcheck_detects_broken_account_and_renders_markdown(db_session):
    bad_acc = DriveAccount(
        name="bad-quark-acc",
        drive_type="quark",
        cookie="",
        enabled=True,
        runtime_status="error",
        probe_fail_count=3,
        last_error="401 cookie expired",
        config_json="{}",
    )
    db_session.add(bad_acc)
    db_session.commit()

    from app.services.selfcheck import checks as sc_checks

    res = sc_checks.check_data_accounts(db_session)
    assert res["status"] == "fail"
    assert "bad-quark-acc" in res["message"]

    # 测试 runner 的 Markdown 渲染
    fake_job = {
        "job_id": "testjob1",
        "status": "failed",
        "started_at": "2026-11-28T10:00:00Z",
        "finished_at": "2026-11-28T10:00:05Z",
        "duration_ms": 5000,
        "summary": {"pass": 1, "warn": 0, "fail": 1, "skip": 0, "total": 2},
        "checks": [res],
        "recommendations": [
            {"priority": 1, "group": "data", "check": res["name"], "title": res["title"], "status": "fail", "action": res["recommendation"]}
        ],
    }
    md = render_selfcheck_markdown(fake_job)
    assert "## 建议修复项" in md
    assert "▶ P1" in md
    assert "bad-quark-acc" in md


# ---------------------------------------------------------------------------
# T6: 调度日历与同分钟 >=3 任务冲突检测
# ---------------------------------------------------------------------------
def test_t6_scheduler_calendar_and_conflict_detection(db_session):
    client = _make_client(db_session)
    r1 = client.get("/api/system/scheduler-calendar", params={"hours": 24})
    assert r1.status_code == 200, r1.text
    cal1 = r1.json()
    assert cal1["total_jobs"] >= 10

    # 将 3 个 DB 调度器配置设为每分钟触发，必然在 2 小时内产生 3 任务并发冲突桶
    from app.services.drive_account_probe_scheduler import get_or_create_drive_account_probe_scheduler_setting
    from app.services.task_scheduler import get_or_create_task_scheduler_setting
    from app.services.tmdb_cache_scheduler import get_or_create_tmdb_cache_scheduler_setting

    for cfg in (
        get_or_create_task_scheduler_setting(db_session),
        get_or_create_drive_account_probe_scheduler_setting(db_session),
        get_or_create_tmdb_cache_scheduler_setting(db_session),
    ):
        cfg.enabled = True
        cfg.crontab = "* * * * *"
    db_session.commit()

    r2 = client.get("/api/system/scheduler-calendar", params={"hours": 2})
    assert r2.status_code == 200, r2.text
    cal2 = r2.json()
    assert cal2["conflict_count"] > 0
    assert cal2["conflicts"][0]["count"] >= 3


# ---------------------------------------------------------------------------
# T7: 播放质量回流看板（summary + top error/slow）
# ---------------------------------------------------------------------------
def test_t7_playback_quality_summary_and_top(db_session):
    for i in range(3):
        playback_records.create_playback_record(
            db_session,
            {
                "media_title": "沙丘2.2024",
                "file_path": "/媒体库/电影/沙丘2.mkv",
                "status_code": 502,
                "error_stage": "upstream_502",
                "error_reason": "502 Bad Gateway",
                "proxy_mode": "302",
                "link_ms": 900,
                "cache_hit": False,
            },
        )
    playback_records.create_playback_record(
        db_session,
        {
            "media_title": "正常电影",
            "file_path": "/媒体库/电影/正常.m3u8",
            "route": "/hls/transcode",
            "status_code": 200,
            "proxy_mode": "hls",
            "link_ms": 120,
            "cache_hit": True,
        },
    )
    db_session.commit()

    client = _make_client(db_session)
    r_sum = client.get("/api/playback/quality-summary", params={"hours": "24"})
    assert r_sum.status_code == 200, r_sum.text
    s = r_sum.json()
    assert s["total_plays"] == 4
    assert s["total_errors"] == 3
    assert s["errors_5xx"] == 3
    assert s["cache_hit_rate"] == 0.25
    assert s["transcode_ratio"] == 0.25

    r_top = client.get("/api/playback/quality/top", params={"kind": "error", "limit": 20, "hours": "7d"})
    assert r_top.status_code == 200, r_top.text
    top_items = r_top.json()["items"]
    assert len(top_items) == 1
    assert top_items[0]["work_title"] == "沙丘2.2024"
    assert top_items[0]["errors"] == 3


# ---------------------------------------------------------------------------
# T8: 凭据健康 + 严禁轮换 credential_encryption_key + 轮换 jwt_secret_key 立即生效
# ---------------------------------------------------------------------------
def test_t8_credentials_health_and_safe_rotation(db_session, tmp_path, monkeypatch):
    sec_file = tmp_path / "secrets.json"
    sec_file.write_text(
        json.dumps(
            {
                "jwt_secret_key": settings.jwt_secret_key,
                "refresh_token_pepper": settings.refresh_token_pepper,
                "internal_runtime_notify_token": settings.internal_runtime_notify_token,
                "credential_encryption_key": settings.credential_encryption_key,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    old_jwt_secret = settings.jwt_secret_key
    monkeypatch.setattr("app.services.credentials_health.secrets_file_path", lambda: sec_file)

    client = _make_client(db_session)
    r_health = client.get("/api/credentials/health")
    assert r_health.status_code == 200, r_health.text
    h = r_health.json()
    assert len(h["secrets"]) == 4
    enc_item = next(s for s in h["secrets"] if s["key"] == "credential_encryption_key")
    assert enc_item["rotatable"] is False

    # 1) 严禁轮换 credential_encryption_key -> 400
    r_forbid = client.post("/api/credentials/rotate/credential_encryption_key", json={"confirm": True})
    assert r_forbid.status_code == 400, r_forbid.text
    assert r_forbid.json()["code"] == "CREDENTIAL_KEY_ROTATION_FORBIDDEN"

    # 2) 轮换 jwt_secret_key：旧 token 立即失效、新 token 有效、且前置备份存在
    old_tok = create_access_token(subject="1", permissions=[])
    assert decode_access_token(old_tok)["sub"] == "1"
    try:
        with patch(
            "app.services.backup_restore.create_backup_snapshot",
            return_value={"ok": True, "filename": "cloudautostrm-backup-test.zip", "files": ["secrets.json"]},
        ) as mock_bkp:
            r_rot = client.post("/api/credentials/rotate/jwt_secret_key", json={"confirm": True})
            assert r_rot.status_code == 200, r_rot.text
            assert mock_bkp.called
            assert r_rot.json()["backup_filename"] == "cloudautostrm-backup-test.zip"

        # 旧 token 立即失效
        with pytest.raises(Exception):
            decode_access_token(old_tok)
        # 新 token 可用
        new_tok = create_access_token(subject="1", permissions=[])
        assert decode_access_token(new_tok)["sub"] == "1"
    finally:
        settings.jwt_secret_key = old_jwt_secret


# ---------------------------------------------------------------------------
# T9: Web Push 订阅 + 410 自动禁用 + 静默期集成
# ---------------------------------------------------------------------------
def test_t9_webpush_subscribe_test_410_disable_and_quiet_hours(db_session):
    client = _make_client(db_session)
    r_key = client.get("/api/push/vapid-public-key")
    assert r_key.status_code == 200, r_key.text
    assert len(r_key.json()["public_key"]) >= 40

    r_sub = client.post(
        "/api/push/subscribe",
        json={
            "endpoint": "https://fcm.googleapis.com/fcm/send/test-ep-001",
            "keys": {"p256dh": "BTestP256dhKeyValue", "auth": "TestAuthSecret"},
        },
    )
    assert r_sub.status_code == 200, r_sub.text

    # 模拟推送成功
    with patch.object(webpush, "_call_pywebpush", return_value=None) as mock_send:
        r_test = client.post("/api/push/test", json={"title": "测试", "body": "内容"})
        assert r_test.status_code == 200, r_test.text
        assert r_test.json()["sent"] == 1
        assert mock_send.called

    # 模拟服务端返回 410 Gone → 自动禁用订阅且不报错
    class _GoneErr(Exception):
        def __init__(self):
            self.response = SimpleNamespace(status_code=410)

    with patch.object(webpush, "_call_pywebpush", side_effect=_GoneErr()):
        r_test2 = client.post("/api/push/test", json={"title": "过期测试", "body": "内容"})
        assert r_test2.status_code == 200, r_test2.text
        assert r_test2.json()["disabled"] == 1
        assert r_test2.json()["ok"] is True

    sub_row = db_session.scalars(select(PushSubscription)).first()
    assert sub_row is not None and sub_row.enabled is False


# ---------------------------------------------------------------------------
# T19: 通知可用性（overview 状态 + 首次保存自动启用 4 事件 + 测试发送落 oplog 且脱敏）
# ---------------------------------------------------------------------------
def test_t19_notify_usability_auto_events_and_test_oplog(db_session):
    from app.api.routes.overview import clear_overview_cache
    from app.api.routes import notifications as notify_route

    clear_overview_cache()
    client = _make_client(db_session)

    # 1) 未配置时 overview.notifications.configured=False
    r_ov = client.get("/api/system/overview", params={"refresh": "true"})
    assert r_ov.status_code == 200, r_ov.text
    assert r_ov.json()["notifications"]["configured"] is False
    assert r_ov.json()["notifications"]["enabled_count"] == 0

    # 2) 首次保存一个 webhook 渠道 -> 返回 auto_enabled_events (4 个) 且 templates 已落库启用
    r_cfg = client.patch(
        "/api/notifications/config",
        json={
            "config": {
                "WEBHOOK_URL": "https://example.com/hook?token=SECRET123",
                "WEBHOOK_METHOD": "POST",
                "__channel_enabled": {"webhook": True},
            }
        },
    )
    assert r_cfg.status_code == 200, r_cfg.text
    auto_ev = r_cfg.json().get("auto_enabled_events") or []
    assert set(auto_ev) == {"task_done", "organize_failed", "reconcile_partial", "library_health_weekly"}

    r_tpl = client.get("/api/notifications/templates")
    assert r_tpl.status_code == 200
    for k in auto_ev:
        assert r_tpl.json()["events"][k]["enabled"] is True

    # 3) 测试发送成功与失败均落 operation_logs(module=notify, action=test)，且脱敏 URL/token
    with patch.object(
        notify_route,
        "send_test",
        return_value=[{"channel": "webhook", "ok": True, "error": None}],
    ):
        r_ok = client.post("/api/notifications/test", json={"title": "T19测试", "content": "ok"})
        assert r_ok.status_code == 200 and r_ok.json()["ok"] is True

    with patch.object(
        notify_route,
        "send_test",
        return_value=[{"channel": "webhook", "ok": False, "error": "POST https://example.com/hook?token=SECRET123 timeout"}],
    ):
        r_fail = client.post("/api/notifications/test", json={"title": "T19测试失败", "content": "fail"})
        assert r_fail.status_code == 200 and r_fail.json()["ok"] is False

    r_logs = client.get("/api/operation-logs", params={"module": "notify", "action": "test"})
    assert r_logs.status_code == 200, r_logs.text
    items = r_logs.json()["items"]
    assert len(items) == 2
    fail_item = next(x for x in items if x["status"] == "failed")
    assert "webhook" in (fail_item["message"] or "")
    assert "SECRET123" not in (fail_item["message"] or "")
    assert "https://example.com" not in (fail_item["message"] or "")


# ---------------------------------------------------------------------------
# T20: 内置定时备份（GET/PUT schedule + 只清 auto 备份保手动/pre-restore + 失败发 backup_failed）
# ---------------------------------------------------------------------------
def test_t20_backup_schedule_prune_and_failure_alert(db_session, tmp_path, monkeypatch):
    from app.services import backup_scheduler

    bdir = tmp_path / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.services.backup_restore.backup_dir", lambda: bdir)

    # 放 3 个 auto 备份 + 1 个 pre-restore + 1 个 manual 备份
    for name in (
        "cloudautostrm-backup-20261125-045000-auto.zip",
        "cloudautostrm-backup-20261126-045000-auto.zip",
        "cloudautostrm-backup-20261127-045000-auto.zip",
        "cloudautostrm-backup-20261126-100000-pre-restore.zip",
        "cloudautostrm-backup-20261126-120000-manual.zip",
    ):
        (bdir / name).write_bytes(b"zip")

    client = _make_client(db_session)
    r_get = client.get("/api/backup/schedule")
    assert r_get.status_code == 200, r_get.text
    s0 = r_get.json()
    assert s0["enabled"] is True and s0["hour"] == 4 and s0["minute"] == 50 and s0["keep"] == 7

    r_put = client.put("/api/backup/schedule", json={"keep": 2, "minute": 52})
    assert r_put.status_code == 200, r_put.text
    assert r_put.json()["keep"] == 2 and r_put.json()["minute"] == 52

    pruned = backup_scheduler.prune_auto_backups(2)
    assert len(pruned) == 1
    remaining = {p.name for p in bdir.iterdir()}
    assert "cloudautostrm-backup-20261126-100000-pre-restore.zip" in remaining
    assert "cloudautostrm-backup-20261126-120000-manual.zip" in remaining
    assert "cloudautostrm-backup-20261125-045000-auto.zip" not in remaining

    # 模拟备份失败 -> status=failed + 触发 backup_failed 通知
    with (
        patch("app.services.backup_restore.create_backup_snapshot", side_effect=RuntimeError("disk full")),
        patch("app.services.notifications.sender.send_runtime") as mock_notify,
    ):
        fail_res = backup_scheduler.run_scheduled_backup(db_session, trigger="test")
        assert fail_res["ok"] is False
        assert mock_notify.called
        assert mock_notify.call_args.kwargs.get("event_key") == "backup_failed"


# ---------------------------------------------------------------------------
# T21: 保留策略补全（含 playback_records 清理 + /api/system/retention + 非空 message）
# ---------------------------------------------------------------------------
def test_t21_retention_cleanup_includes_playback_records(db_session):
    from datetime import datetime, timedelta, timezone
    from app.models.playback_record import PlaybackRecord

    old_dt = (datetime.now(timezone.utc) - timedelta(days=120)).replace(tzinfo=None)
    db_session.add(
        PlaybackRecord(
            route="/dl/old",
            proxy_mode="302",
            media_title="旧播放记录",
            status_code=302,
            created_at=old_dt,
        )
    )
    db_session.add(
        OperationLog(
            module="task",
            action="run",
            trigger="manual",
            status="success",
            summary="old log",
            started_at=old_dt,
        )
    )
    db_session.commit()

    client = _make_client(db_session)
    r_ret = client.get("/api/system/retention")
    assert r_ret.status_code == 200, r_ret.text
    assert r_ret.json()["playback_records_retention_days"] == 90

    r_clean = client.post(
        "/api/system/maintenance/cleanup",
        json={"operation_logs_retention_days": 90, "monitor_file_records_retention_days": 180, "playback_records_retention_days": 90, "dry_run": False},
    )
    assert r_clean.status_code == 200, r_clean.text
    body = r_clean.json()
    assert body["deleted"]["operation_logs"] >= 1
    assert body["deleted"]["playback_records"] >= 1

    r_ret2 = client.get("/api/system/retention")
    assert r_ret2.status_code == 200
    assert "播放记录" in (r_ret2.json()["last_run"]["message"] or "")

