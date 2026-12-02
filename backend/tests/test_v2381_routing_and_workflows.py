"""v2.38.1 单元测试：/dl2/ 多账号权重负载均衡、智能最优选路、lsdir 缓存精准亲和 + 工作流防冲突方案 A。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services import dl2_redirect, dl302_settings
from app.services.monitor_organize import runner as mo_runner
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


def _make_account(
    db,
    *,
    name: str,
    drive_type: str = "115",
    priority: int = 100,
    is_default: bool = False,
    dl2_weight: int = 100,
    runtime_status: str = "active",
) -> DriveAccount:
    acc = DriveAccount(
        name=name,
        drive_type=drive_type,
        cookie="UID=1;CID=2;SEID=3",
        config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "dl2_weight": dl2_weight}),
        enabled=True,
        is_default=is_default,
        priority=priority,
        runtime_status=runtime_status,
    )
    db.add(acc)
    db.flush()
    return acc


def test_dl302_routing_config_persistence_and_validation(db_session):
    setting = dl302_settings.get_or_create_dl302_setting(db_session)
    cfg0 = dl302_settings.load_dl302_config(setting)
    assert cfg0["dl2_route_strategy"] == "priority"
    assert cfg0["dl2_prefer_cached_account"] is True

    updated_row = dl302_settings.update_dl302_setting(
        db_session,
        payload={
            "dl2_route_strategy": "smart",
            "dl2_prefer_cached_account": False,
        },
    )
    updated = dl302_settings.load_dl302_config(updated_row)
    assert updated["dl2_route_strategy"] == "smart"
    assert updated["dl2_prefer_cached_account"] is False

    # 策略缓存已失效，重新读取命中新策略
    strategy, prefer = dl2_redirect.get_dl2_routing_policy(db_session)
    assert strategy == "smart"
    assert prefer is False

    with pytest.raises(ApiError):
        dl302_settings.update_dl302_setting(db_session, payload={"dl2_route_strategy": "invalid_mode"})


def test_swrr_weight_distribution_and_backup_zero_weight(db_session):
    router = dl2_redirect._Dl2AccountRouter()
    a1 = _make_account(db_session, name="115-主号", priority=1, is_default=True, dl2_weight=70)
    a2 = _make_account(db_session, name="115-副号", priority=2, dl2_weight=30)
    a3 = _make_account(db_session, name="115-备胎", priority=3, dl2_weight=0)

    picks: dict[int, int] = {a1.id: 0, a2.id: 0, a3.id: 0}
    for _ in range(10):
        ordered = router.order_candidates("115", [a1, a2, a3], strategy="weighted_rr", prefer_cached=False)
        assert ordered[-1].id == a3.id  # 权重为 0 的备胎永远排在末尾供 Failover
        picks[ordered[0].id] += 1

    assert picks[a1.id] == 7
    assert picks[a2.id] == 3
    assert picks[a3.id] == 0


def test_smart_routing_latency_cooldown_and_vip_limit(db_session):
    router = dl2_redirect._Dl2AccountRouter()
    fast_acc = _make_account(db_session, name="189-VIP快号", priority=2, dl2_weight=100)
    slow_acc = _make_account(db_session, name="189-非会员慢号", priority=1, is_default=True, dl2_weight=100)

    # 模拟 slow_acc 延迟高且触发非会员大文件报错，fast_acc 低延迟成功
    for _ in range(5):
        router.record_outcome(fast_acc.id, fast_acc.name, "189", ok=True, resolve_ms=90.0, weight=100)
    for _ in range(3):
        router.record_outcome(slow_acc.id, slow_acc.name, "189", ok=True, resolve_ms=1900.0, weight=100)
    router.record_outcome(slow_acc.id, slow_acc.name, "189", ok=False, error_text="400 FileTooLarge 非会员大文件限制", weight=100)

    # 大文件（>=500MB）直接把非会员受限号降权到后方
    ordered_big = router.order_candidates(
        "189",
        [slow_acc, fast_acc],
        strategy="smart",
        prefer_cached=False,
        file_size_hint=2 * 1024 * 1024 * 1024,
    )
    assert ordered_big[0].id == fast_acc.id

    # 429 频控进入冷却后，立即退居健康号之后
    router.record_outcome(fast_acc.id, fast_acc.name, "189", ok=False, error_text="HTTP 429 Too Many Requests", weight=100)
    snap = router.snapshot(strategy="smart", prefer_cached=True, db_accounts=[slow_acc, fast_acc])
    by_id = {item["account_id"]: item for item in snap["accounts"]}
    assert by_id[fast_acc.id]["in_cooldown"] is True
    assert by_id[slow_acc.id]["vip_limited"] is True


def test_lsdir_cache_affinity_prioritizes_cached_account(db_session):
    router = dl2_redirect._Dl2AccountRouter()
    a1 = _make_account(db_session, name="夸克1", drive_type="quark", priority=1, is_default=True, dl2_weight=100)
    a2 = _make_account(db_session, name="夸克2", drive_type="quark", priority=2, dl2_weight=50)

    # 仅 a2 的 lsdir 缓存命中该文件 → 开启 prefer_cached 时直接优先选 a2
    ordered_hit = router.order_candidates(
        "quark",
        [a1, a2],
        strategy="priority",
        prefer_cached=True,
        cached_ids={a2.id},
    )
    assert [a.id for a in ordered_hit] == [a2.id, a1.id]

    # 关闭 prefer_cached → 回到主备顺序
    ordered_off = router.order_candidates(
        "quark",
        [a1, a2],
        strategy="priority",
        prefer_cached=False,
        cached_ids={a2.id},
    )
    assert [a.id for a in ordered_off] == [a1.id, a2.id]


def test_detect_workflow_conflicts_and_skip_post_actions_resolution(db_session):
    src = MonitorSource(
        name="115待整理",
        source_type="account",
        account_name="115-主号",
        dir_path="/待整理",
        poll_seconds=600,
        enabled=True,
    )
    db_session.add(src)
    db_session.flush()

    task = MonitorOrganizeTask(
        name="剧集自动整理",
        source_id=src.id,
        target_root="/影视库",
        mode="dry_run",
        post_actions_json=json.dumps(["strm", "refresh"]),
        enabled=True,
    )
    db_session.add(task)
    db_session.flush()

    steps_conflict = [
        {"module": "monitor_organize", "name": "整理", "enabled": True, "config": {"task_ids": [task.id], "mode": "apply"}},
        {"module": "strm_generate", "name": "STRM", "enabled": True, "config": {}},
        {"module": "media_refresh", "name": "刷库", "enabled": True, "config": {}},
    ]
    conflicts = wf_engine.detect_workflow_conflicts(
        db_session,
        enabled=True,
        trigger_type="cron",
        crontab="0 */2 * * *",
        steps=steps_conflict,
    )
    codes = {c["code"] for c in conflicts}
    assert "monitor_poll_overlap" in codes
    assert "post_actions_duplicate" in codes
    assert "mode_override_plan" in codes

    dup = next(c for c in conflicts if c["code"] == "post_actions_duplicate")
    assert set(dup["overlapping_actions"]) == {"strm", "refresh"}
    assert dup["step_index"] == 0

    # 开启 skip_post_actions=True 且改为 plan + manual 后，3 项冲突全部清零
    steps_clean = [
        {
            "module": "monitor_organize",
            "name": "整理",
            "enabled": True,
            "config": {"task_ids": [task.id], "mode": "plan", "skip_post_actions": True},
        },
        {"module": "strm_generate", "name": "STRM", "enabled": True, "config": {}},
        {"module": "media_refresh", "name": "刷库", "enabled": True, "config": {}},
    ]
    clean = wf_engine.detect_workflow_conflicts(
        db_session,
        enabled=True,
        trigger_type="manual",
        crontab=None,
        steps=steps_clean,
    )
    assert clean == []


def test_monitor_organize_runner_skip_post_actions(db_session, tmp_path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()
    src = MonitorSource(
        name="本地测试源",
        source_type="local",
        account_name="",
        dir_path=str(src_dir),
        poll_seconds=0,
        enabled=True,
    )
    db_session.add(src)
    db_session.flush()
    task = MonitorOrganizeTask(
        name="本地测试整理",
        source_id=src.id,
        target_root=str(dst_dir),
        mode="apply",
        post_actions_json=json.dumps(["strm", "nfo", "refresh", "notify"]),
        enabled=True,
    )
    db_session.add(task)
    db_session.commit()

    called = {"refresh_hook": 0, "post_actions": 0}

    def fake_refresh(*args, **kwargs):
        called["refresh_hook"] += 1

    def fake_post(*args, **kwargs):
        called["post_actions"] += 1
        return {"ok": True}

    with (
        patch.object(mo_runner, "_run_refresh_hook", side_effect=fake_refresh),
        patch.object(mo_runner, "run_post_actions", side_effect=fake_post),
    ):
        run = mo_runner.run_task(db_session, task, mode="apply", trigger="workflow", skip_post_actions=True)

    assert called["refresh_hook"] == 0
    assert called["post_actions"] == 0
    stats = json.loads(run.stats_json or "{}")
    assert stats.get("post_actions") == {"skipped": "workflow_takeover"}
    assert "工作流已接管后置动作" in (run.log_text or "")
