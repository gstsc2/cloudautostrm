"""覆盖：监控整理跨进程数据库锁 + 启动 running 态回收 + 工作流启动回收 + 业务凭据 Fernet 落库加密。"""

from __future__ import annotations

import os
import time
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.core.crypto import ENC_PREFIX, decrypt_secret, encrypt_secret, is_encrypted
from app.models.drive_account import DriveAccount
from app.models.hdhive_account import HDHiveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_organize_lock import MonitorOrganizeTaskLock
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.notification_setting import NotificationSetting
from app.models.openlist_setting import OpenListSetting
from app.models.subreq import SubreqChannelState
from app.models.tmdb_setting import TMDBSetting
from app.models.workflow import Workflow, WorkflowRun, WorkflowRunStep
from app.services.monitor_organize import runner as org_runner
from app.services.workflows import engine as wf_engine


def _seed_monitor_task(db_session):
    src = MonitorSource(
        name="本地测试源",
        source_type="local",
        account_name="",
        dir_path="/tmp/test_src",
        enabled=True,
    )
    db_session.add(src)
    db_session.flush()
    task = MonitorOrganizeTask(
        name="测试整理任务",
        source_id=src.id,
        target_root="/tmp/test_dst",
        enabled=True,
    )
    db_session.add(task)
    db_session.flush()
    return src, task


# ---------------------------------------------------------------- 1. 监控整理跨进程 DB 锁与停止信号


def test_monitor_organize_db_lock_cross_process_and_stop(db_session):
    _src, task = _seed_monitor_task(db_session)
    db_session.commit()

    # 模拟另一个进程已持有 DB 锁（本进程 _ACTIVE_TASKS 为空）
    org_runner._ACTIVE_TASKS.clear()
    org_runner._STOP_EVENTS.clear()
    now = time.time()
    db_session.add(
        MonitorOrganizeTaskLock(
            task_id=task.id,
            run_id=9001,
            owner="pid:99999:tid:1",
            stop_requested=False,
            locked_at_epoch=now,
            expires_at_epoch=now + 600,
        )
    )
    db_session.commit()

    assert org_runner.is_task_running(task.id, db=db_session) is True
    assert org_runner.get_active_run_id(task.id, db=db_session) == 9001

    # 另一进程尝试占锁必须被拦截
    with pytest.raises(org_runner.MonitorOrganizeError):
        org_runner.acquire_task_lock(task.id, 9002, db=db_session)

    # 跨进程停止信号落库可见
    stopped_rid = org_runner.request_stop(task.id, db=db_session)
    assert stopped_rid == 9001
    assert org_runner.is_stop_requested(9001, db=db_session) is True

    # 过期锁可被新运行安全接管
    lock_row = db_session.get(MonitorOrganizeTaskLock, task.id)
    lock_row.expires_at_epoch = now - 10
    db_session.commit()
    ev = org_runner.acquire_task_lock(task.id, 9003, db=db_session)
    assert ev is not None
    assert org_runner.get_active_run_id(task.id, db=db_session) == 9003
    org_runner.release_task_lock(task.id, 9003, db=db_session)
    assert db_session.get(MonitorOrganizeTaskLock, task.id) is None


# ---------------------------------------------------------------- 2. 重启时回收 running 状态（监控整理 + 工作流）


def test_startup_recovery_reclaims_running_monitor_and_workflow_runs(db_session):
    src, task = _seed_monitor_task(db_session)
    orphan_run = MonitorOrganizeRun(
        task_id=task.id,
        source_id=src.id,
        mode="apply",
        status="running",
        trigger="manual",
        log_text="已扫描 10 个文件",
    )
    db_session.add(orphan_run)
    db_session.flush()
    db_session.add(
        MonitorOrganizeTaskLock(
            task_id=task.id,
            run_id=orphan_run.id,
            owner="pid:1:tid:1",
            stop_requested=False,
            locked_at_epoch=time.time(),
            expires_at_epoch=time.time() + 3600,
        )
    )

    wf = Workflow(uid="wf_orphan_1", name="重启测试流", trigger_type="manual", on_failure="stop", steps_json="[]")
    db_session.add(wf)
    db_session.flush()
    wf_run = WorkflowRun(run_uid="run_orphan_1", workflow_id=wf.id, trigger_source="manual", status="running")
    db_session.add(wf_run)
    db_session.flush()
    wf_step = WorkflowRunStep(run_id=wf_run.id, seq=1, module="media_refresh", step_name="刷库", status="running")
    db_session.add(wf_step)
    db_session.commit()

    recovered_org = org_runner.recover_running_monitor_organize_runs_on_startup(db_session)
    released_locks = org_runner.release_all_monitor_organize_locks_on_startup(db_session)
    recovered_wf = wf_engine.recover_running_workflow_runs_on_startup(db_session)
    db_session.commit()

    assert recovered_org == 1
    assert released_locks == 1
    assert recovered_wf == 1

    db_session.refresh(orphan_run)
    assert orphan_run.status == "stopped"
    assert orphan_run.finished_at is not None
    assert "restarted" in (orphan_run.message or "")
    assert "服务重启" in (orphan_run.log_text or "")
    assert db_session.get(MonitorOrganizeTaskLock, task.id) is None

    db_session.refresh(wf_run)
    db_session.refresh(wf_step)
    assert wf_run.status == "stopped"
    assert wf_run.finished_at is not None
    assert wf_step.status == "stopped"
    assert wf_step.finished_at is not None


# ---------------------------------------------------------------- 3. 业务凭据 Fernet 透明落库加密


def test_credential_encryption_at_rest_and_legacy_plaintext_compat(db_session):
    ct = encrypt_secret("top-secret-token")
    assert is_encrypted(ct)
    assert ct != "top-secret-token"
    assert encrypt_secret(ct) == ct  # 幂等不二次加密
    assert decrypt_secret(ct) == "top-secret-token"
    assert decrypt_secret("legacy-plain-value") == "legacy-plain-value"  # 兼容旧明文

    # 写入各类业务凭据模型
    target = ExternalMediaTarget(
        name="飞牛测试",
        kind="fnv",
        url="http://127.0.0.1:5666",
        token="fnv-tok-123",
        password="fnv-pwd-456",
        secret="fnv-sec-789",
        api_key="fnv-key-000",
    )
    hd = HDHiveAccount(name="hd1", app_secret="hd-sec", access_token="hd-at", refresh_token="hd-rt")
    ch = SubreqChannelState(channel="telegram", config_json='{"bot_token":"tg-secret-999"}')
    wf = Workflow(uid="wf_sec_1", name="密钥测试", trigger_type="webhook", webhook_token="wh-tok-abcdef", steps_json="[]")
    tmdb = TMDBSetting(id=1, config_json='{"api_key":"tmdb-key-xyz"}')
    notif = NotificationSetting(id=1, config_json='{"bark_url":"https://api.day.app/secret"}')
    ol = OpenListSetting(id=1, url="http://127.0.0.1:5244", token="openlist-tok-555")
    # 非 dl302 网盘（aliyun）：默认落密文
    acc_ali = DriveAccount(cookie="ali-refresh-token-secret", drive_type="aliyun", name="阿里测试", config_json='{"refresh_token":"ali-rt"}')
    # dl302 共享网盘（quark）：默认保持 dl302 二进制可读；开启 DRIVE_CREDENTIALS_ENCRYPT_ALL=1 时加密
    acc_quark = DriveAccount(cookie="quark-cookie-raw", drive_type="quark", name="夸克测试", config_json='{"cookie":"quark-cookie-raw"}')

    db_session.add_all([target, hd, ch, wf, tmdb, notif, ol, acc_ali, acc_quark])
    db_session.commit()

    # 直接查底层 SQL 验证落盘内容确实为 enc:v1: 密文
    raw_target = db_session.execute(
        text("SELECT token, password, secret, api_key FROM external_media_targets WHERE id = :id"),
        {"id": target.id},
    ).one()
    for col in raw_target:
        assert str(col).startswith(ENC_PREFIX), f"明文泄漏: {col}"

    raw_hd = db_session.execute(
        text("SELECT app_secret, access_token, refresh_token FROM hdhive_accounts WHERE id = :id"),
        {"id": hd.id},
    ).one()
    for col in raw_hd:
        assert str(col).startswith(ENC_PREFIX)

    raw_ch = db_session.execute(text("SELECT config_json FROM subreq_channel_states WHERE id = :id"), {"id": ch.id}).scalar_one()
    raw_wf = db_session.execute(text("SELECT webhook_token FROM workflows WHERE id = :id"), {"id": wf.id}).scalar_one()
    raw_tmdb = db_session.execute(text("SELECT config_json FROM tmdb_settings WHERE id = 1")).scalar_one()
    raw_notif = db_session.execute(text("SELECT config_json FROM notification_settings WHERE id = 1")).scalar_one()
    raw_ol = db_session.execute(text("SELECT token FROM openlist_settings WHERE id = 1")).scalar_one()
    raw_ali = db_session.execute(text("SELECT cookie, config_json FROM drive_accounts WHERE id = :id"), {"id": acc_ali.id}).one()
    raw_quark = db_session.execute(text("SELECT cookie FROM drive_accounts WHERE id = :id"), {"id": acc_quark.id}).scalar_one()

    assert str(raw_ch).startswith(ENC_PREFIX)
    assert str(raw_wf).startswith(ENC_PREFIX)
    assert str(raw_tmdb).startswith(ENC_PREFIX)
    assert str(raw_notif).startswith(ENC_PREFIX)
    assert str(raw_ol).startswith(ENC_PREFIX)
    assert str(raw_ali[0]).startswith(ENC_PREFIX) and str(raw_ali[1]).startswith(ENC_PREFIX)
    # v2.33.0: 移除 Go dl302 后全部 10 大网盘默认开启 Fernet 落库加密
    assert str(raw_quark).startswith(ENC_PREFIX)

    # ORM 透明读取必须还原原始明文
    db_session.expire_all()
    assert db_session.get(ExternalMediaTarget, target.id).password == "fnv-pwd-456"
    assert db_session.get(HDHiveAccount, hd.id).access_token == "hd-at"
    assert db_session.get(SubreqChannelState, ch.id).config_json == '{"bot_token":"tg-secret-999"}'
    assert db_session.get(Workflow, wf.id).webhook_token == "wh-tok-abcdef"
    assert db_session.get(TMDBSetting, 1).config_json == '{"api_key":"tmdb-key-xyz"}'
    assert db_session.get(NotificationSetting, 1).config_json == '{"bark_url":"https://api.day.app/secret"}'
    assert db_session.get(OpenListSetting, 1).token == "openlist-tok-555"
    assert db_session.get(DriveAccount, acc_ali.id).cookie == "ali-refresh-token-secret"
    assert db_session.get(DriveAccount, acc_quark.id).cookie == "quark-cookie-raw"

    # 显式设置 DRIVE_CREDENTIALS_ENCRYPT_ALL=0 时支持回退旧模式（兼容极少数外部直读场景）
    with patch.dict(os.environ, {"DRIVE_CREDENTIALS_ENCRYPT_ALL": "0"}):
        acc_quark_plain = DriveAccount(cookie="quark-legacy-plain", drive_type="quark", name="夸克兼容明文")
        db_session.add(acc_quark_plain)
        db_session.commit()
        raw_plain = db_session.execute(
            text("SELECT cookie FROM drive_accounts WHERE id = :id"), {"id": acc_quark_plain.id}
        ).scalar_one()
        assert raw_plain == "quark-legacy-plain"
        db_session.expire_all()
        assert db_session.get(DriveAccount, acc_quark_plain.id).cookie == "quark-legacy-plain"

    # 模拟存量老库直接写明文，ORM 读取完全兼容不报错
    db_session.execute(
        text("INSERT INTO openlist_settings (id, url, token) VALUES (2, 'http://old', 'plain-legacy-token')")
    )
    db_session.commit()
    assert db_session.get(OpenListSetting, 2).token == "plain-legacy-token"
