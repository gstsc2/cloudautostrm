"""T4 (R2-111): 自动换链多维质量守门 + 沉浸版命名解析 + 一键回滚 6+ 例回归测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
import app.models  # noqa: F401
from app.models.operation_log import OperationLog
from app.models.task import Task
from app.schemas.task_browse import SharePreviewBatchItemOut, SharePreviewBatchLatestOut
from app.services import drama_share_autoupdate


def _make_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _preview_item(
    *,
    shareurl: str,
    latest_name: str,
    latest_size: int,
    video_count: int,
    total_bytes: int,
    max_file_size: int | None = None,
    sample_names: list[str] | None = None,
    drive_type: str = "quark",
) -> SharePreviewBatchItemOut:
    return SharePreviewBatchItemOut(
        shareurl=shareurl,
        drive_type=drive_type,
        ok=True,
        latest_video=SharePreviewBatchLatestOut(
            fid="fid1",
            name=latest_name,
            size=latest_size,
        ),
        video_count=video_count,
        total_bytes=total_bytes,
        max_file_size=max_file_size or latest_size,
        sample_names=sample_names or [latest_name],
    )


def test_01_r2111_real_incident_blocks_downgrade_and_preserves_main_link():
    """真实事故复现：37 文件 182.8 GiB 4K 主链 c9a1e7d398af vs 2 文件 2.3 GiB 低码源 8a68b43411ea → skip_downgrade 且主链不变。"""
    Session = _make_session()
    old_url = "https://pan.quark.cn/s/c9a1e7d398af"
    bad_url = "https://pan.quark.cn/s/8a68b43411ea"

    old_preview = _preview_item(
        shareurl=old_url,
        latest_name="2026.11.27_沉浸版第7期（上）_4K.mp4",
        latest_size=int(8.64 * 1024**3),
        video_count=37,
        total_bytes=int(182.8 * 1024**3),
    )
    bad_preview = _preview_item(
        shareurl=bad_url,
        latest_name="20261126第7期上.mp4",
        latest_size=int(1.26 * 1024**3),
        video_count=2,
        total_bytes=int(2.3 * 1024**3),
        sample_names=["20261126第7期上.mp4", "20261126第7期下.mp4"],
    )

    with Session() as db:
        task = Task(
            task_uid="r2111-task-3",
            taskname="后会友期",
            task_type="drama",
            shareurl=old_url,
            savepath="/转存目录/后会友期",
            enabled=True,
            extra_json=json.dumps(
                {"auto_search": {"enabled": True, "preferred_drives": ["quark"]}},
                ensure_ascii=False,
            ),
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        def _fake_preview(_db, urls, **_kw):
            out = {}
            for u in urls:
                if u == old_url:
                    out[u] = old_preview
                elif u == bad_url:
                    out[u] = bad_preview
            return out, False

        def _fake_fetch(_db, *, keyword: str, deep: int = 0, drive_type=None):
            return (
                [{"shareurl": bad_url, "taskname": "后会友期 更新至第8期", "datetime": "2026-11-28 10:00:00"}],
                False,
                None,
            )

        with (
            patch.object(drama_share_autoupdate, "_preview_by_shareurl", side_effect=_fake_preview),
            patch.object(drama_share_autoupdate, "fetch_task_suggestions", side_effect=_fake_fetch),
        ):
            res = drama_share_autoupdate.resolve_drama_shareurl_update(db, task, respect_toggle=False)
            db.commit()

        assert res["updated"] is False
        assert res["reason"] == "skip_downgrade"
        assert task.shareurl == old_url
        oplog = db.execute(
            select(OperationLog).where(
                OperationLog.module == "drama_auto_search",
                OperationLog.action == "skip_downgrade",
            )
        ).scalars().first()
        assert oplog is not None
        detail = json.loads(oplog.detail_json or "{}")
        assert detail["diff"]["old"]["files"] == 37
        assert detail["diff"]["new"]["files"] == 2


def test_02_real_upgrade_38_files_switches_and_records_diff():
    """候选为真更新的 38 文件 191 GiB 4K 源（第8期）→ 正常换链并落结构化 diff。"""
    Session = _make_session()
    old_url = "https://pan.quark.cn/s/c9a1e7d398af"
    good_url = "https://pan.quark.cn/s/good38files01"

    old_preview = _preview_item(
        shareurl=old_url,
        latest_name="2026.11.27_沉浸版第7期（上）_4K.mp4",
        latest_size=int(8.64 * 1024**3),
        video_count=37,
        total_bytes=int(182.8 * 1024**3),
    )
    good_preview = _preview_item(
        shareurl=good_url,
        latest_name="2026.12.04_沉浸版第8期（上）_4K.mp4",
        latest_size=int(8.70 * 1024**3),
        video_count=38,
        total_bytes=int(191.5 * 1024**3),
    )

    with Session() as db:
        task = Task(
            task_uid="r2111-task-upgrade",
            taskname="后会友期",
            task_type="drama",
            shareurl=old_url,
            savepath="/转存目录/后会友期",
            enabled=True,
            extra_json=json.dumps(
                {"auto_search": {"enabled": True, "preferred_drives": ["quark"]}},
                ensure_ascii=False,
            ),
        )
        db.add(task)
        db.commit()
        db.refresh(task)

        def _fake_preview(_db, urls, **_kw):
            return ({u: (old_preview if u == old_url else good_preview) for u in urls}, False)

        def _fake_fetch(_db, *, keyword: str, deep: int = 0, drive_type=None):
            return (
                [{"shareurl": good_url, "taskname": "后会友期 4K 更新至第8期", "datetime": "2026-12-04 10:00:00"}],
                False,
                None,
            )

        with (
            patch.object(drama_share_autoupdate, "_preview_by_shareurl", side_effect=_fake_preview),
            patch.object(drama_share_autoupdate, "fetch_task_suggestions", side_effect=_fake_fetch),
        ):
            res = drama_share_autoupdate.resolve_drama_shareurl_update(db, task, respect_toggle=False)
            db.commit()

        assert res["updated"] is True
        assert task.shareurl == good_url
        assert res["diff"]["old"]["shareurl"] == old_url
        assert res["diff"]["new"]["shareurl"] == good_url
        assert res["diff"]["old"]["files"] == 37
        assert res["diff"]["new"]["files"] == 38
        saved_extra = json.loads(task.extra_json or "{}")
        assert saved_extra["auto_search"]["last_switch_diff"]["old"]["shareurl"] == old_url


def test_03_immersive_naming_resolved_as_s01e07():
    """沉浸版命名 `2026.11.27_沉浸版第7期（上）_4K.mp4` 必须准确解析为 S01E07。"""
    pv = _preview_item(
        shareurl="https://pan.quark.cn/s/c9a1e7d398af",
        latest_name="2026.11.27_沉浸版第7期（上）_4K.mp4",
        latest_size=8_000_000_000,
        video_count=37,
        total_bytes=180_000_000_000,
    )
    assert drama_share_autoupdate._resolve_current_progress(pv) == (1, 7)


def test_04_single_file_candidate_blocked_against_multi_file_source():
    """只有 1 个文件的候选源面对 12 集全量主链 → 命中 skip_downgrade。"""
    cur = {
        "shareurl": "https://pan.quark.cn/s/full12",
        "files": 12,
        "bytes": 60 * 1024**3,
        "max_file_size": 5 * 1024**3,
        "season": 1,
        "episode": 12,
        "max_ep": "S01E12",
        "resolution_rank": 4,
        "resolution": "4K",
    }
    cand = {
        "shareurl": "https://pan.quark.cn/s/only1",
        "files": 1,
        "bytes": 5 * 1024**3,
        "max_file_size": 5 * 1024**3,
        "season": 1,
        "episode": 13,
        "max_ep": "S01E13",
        "resolution_rank": 4,
        "resolution": "4K",
    }
    ok, reason, _diff = drama_share_autoupdate.evaluate_share_candidate_upgrade(cur, cand, allow_downgrade=False)
    assert ok is False
    assert reason == "skip_downgrade"


def test_05_same_size_higher_resolution_4k_upgrades_from_1080p():
    """同集数、字节数相近（≥80%）但分辨率更高（1080p → 4K）→ 允许升级。"""
    cur = {
        "shareurl": "https://pan.quark.cn/s/src1080",
        "files": 10,
        "bytes": 40 * 1024**3,
        "max_file_size": 4 * 1024**3,
        "season": 1,
        "episode": 10,
        "max_ep": "S01E10",
        "resolution_rank": 3,
        "resolution": "1080p",
    }
    cand = {
        "shareurl": "https://pan.quark.cn/s/src4k",
        "files": 10,
        "bytes": 42 * 1024**3,
        "max_file_size": 4 * 1024**3,
        "season": 1,
        "episode": 10,
        "max_ep": "S01E10",
        "resolution_rank": 4,
        "resolution": "4K",
    }
    ok, reason, _diff = drama_share_autoupdate.evaluate_share_candidate_upgrade(cur, cand, allow_downgrade=False)
    assert ok is True
    assert reason == "upgrade_resolution"


def test_06_allow_downgrade_override_permits_explicit_switch():
    """当显式配置 allow_downgrade=True 时可放行降级换链（默认 False）。"""
    cur = {
        "shareurl": "https://pan.quark.cn/s/a",
        "files": 37,
        "bytes": 182 * 1024**3,
        "max_file_size": 8 * 1024**3,
        "season": 1,
        "episode": 7,
        "max_ep": "S01E07",
        "resolution_rank": 4,
        "resolution": "4K",
    }
    cand = {
        "shareurl": "https://pan.quark.cn/s/b",
        "files": 2,
        "bytes": 2 * 1024**3,
        "max_file_size": 1 * 1024**3,
        "season": 1,
        "episode": 8,
        "max_ep": "S01E08",
        "resolution_rank": 3,
        "resolution": "1080p",
    }
    ok_default, reason_default, _ = drama_share_autoupdate.evaluate_share_candidate_upgrade(cur, cand)
    assert ok_default is False and reason_default == "skip_downgrade"

    ok_allow, reason_allow, _ = drama_share_autoupdate.evaluate_share_candidate_upgrade(
        cur, cand, allow_downgrade=True
    )
    assert ok_allow is True and reason_allow == "upgrade_episode"
