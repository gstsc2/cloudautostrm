"""v2.57.1 回归测试：STRM 伴随偏好持久化、全量/增量伴随联动与全局调度暂停全覆盖。"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.core.errors import ApiError
from app.db.session import SessionLocal
from app.services import backup_restore, dl302_settings, dl302_strm, quota_scheduler
from app.services.post_ingest_pipeline import PostIngestPipeline, PostIngestRequest


def test_dl302_sidecar_prefs_persist_and_validate() -> None:
    db = SessionLocal()
    try:
        item = dl302_settings.get_or_create_dl302_setting(db)
        cfg0 = dl302_settings.load_dl302_config(item)
        assert cfg0["strm_sidecar_categories"] == ["subtitle", "nfo", "artwork"]
        assert cfg0["strm_sidecar_max_files"] == 200
        assert cfg0["strm_sidecar_overwrite_existing"] is False

        item = dl302_settings.update_dl302_setting(
            db,
            payload={
                "strm_mirror_sidecars": True,
                "strm_sidecar_categories": ["artwork", "subtitle"],
                "strm_sidecar_max_files": 500,
                "strm_sidecar_overwrite_existing": True,
            },
        )
        db.commit()
        cfg1 = dl302_settings.load_dl302_config(item)
        assert cfg1["strm_mirror_sidecars"] is True
        # 顺序按规范化列表保留
        assert cfg1["strm_sidecar_categories"] == ["subtitle", "artwork"]
        assert cfg1["strm_sidecar_max_files"] == 500
        assert cfg1["strm_sidecar_overwrite_existing"] is True

        # 空类型与越界上限必须拒绝
        with pytest.raises(ApiError):
            dl302_settings.update_dl302_setting(db, payload={"strm_sidecar_categories": []})
        with pytest.raises(ApiError):
            dl302_settings.update_dl302_setting(db, payload={"strm_sidecar_max_files": 5})

        # 声明式配置白名单包含 3 个新字段
        for key in ("strm_sidecar_categories", "strm_sidecar_max_files", "strm_sidecar_overwrite_existing"):
            assert key in backup_restore._DECLARATIVE_DL302_KEYS
    finally:
        db.close()


def test_post_ingest_honors_sidecar_prefs_and_full_library_scope() -> None:
    db = SessionLocal()
    try:
        dl302_settings.update_dl302_setting(
            db,
            payload={
                "strm_enabled": True,
                "strm_mirror_sidecars": True,
                "strm_sidecar_categories": ["subtitle"],
                "strm_sidecar_max_files": 350,
                "strm_sidecar_overwrite_existing": True,
            },
        )
        db.commit()

        pipe = PostIngestPipeline()
        captured: list[dict] = []

        def _fake_mirror(**kwargs):
            captured.append(dict(kwargs))
            return {"ok": True, "mirrored_files": 2, "mirrored_dirs": ["Movies/A"]}

        with patch("app.services.dl302_strm_parts.sidecar_mirror.run_sidecar_mirror_once", side_effect=_fake_mirror):
            # 1) 全量同步场景：changed_dirs 为空但 sidecar_full_library=True -> 仍触发全库补漏 (dirty_dirs=None)
            res_full = pipe.run_sync(
                PostIngestRequest(
                    account_id=7,
                    storage_kind="cloud",
                    root_dir="/strm",
                    changed_dirs=[],
                    sidecar_full_library=True,
                    trigger="sync:full",
                    want_strm=False,
                    want_sidecar=True,
                    want_nfo=False,
                    want_media_refresh=False,
                    want_cas=False,
                    want_prewarm=False,
                ),
                db=db,
            )
            assert res_full["stages"]["sidecar"] == "ok"
            assert len(captured) == 1
            assert captured[0]["dirty_dirs"] is None
            assert captured[0]["account_id"] == 7
            assert captured[0]["categories"] == ["subtitle"]
            assert captured[0]["max_files"] == 350
            assert captured[0]["overwrite_existing"] is True

            # 2) 增量同步场景：仅补变动目录 (dirty_dirs={"TV/Show"})
            res_inc = pipe.run_sync(
                PostIngestRequest(
                    account_id=7,
                    storage_kind="cloud",
                    root_dir="/strm",
                    changed_dirs=["TV/Show"],
                    sidecar_full_library=False,
                    trigger="sync:incremental",
                    want_strm=False,
                    want_sidecar=True,
                    want_nfo=False,
                    want_media_refresh=False,
                    want_cas=False,
                    want_prewarm=False,
                ),
                db=db,
            )
            assert res_inc["stages"]["sidecar"] == "ok"
            assert len(captured) == 2
            assert captured[1]["dirty_dirs"] == {"TV/Show"}
            assert captured[1]["categories"] == ["subtitle"]
            assert captured[1]["max_files"] == 350

        # 3) _dispatch_strm_phase3_post_hooks: 全量同步即使 changed_dirs=[] 也应入队
        enqueued: list[PostIngestRequest] = []

        def _fake_enqueue(req: PostIngestRequest):
            enqueued.append(req)
            return {"ok": True, "queued": True}

        with patch("app.services.post_ingest_pipeline.post_ingest_pipeline.enqueue", side_effect=_fake_enqueue):
            out = dl302_strm._dispatch_strm_phase3_post_hooks(
                config={"strm_mirror_sidecars": True, "strm_auto_refresh_media": False},
                root_dir="/strm",
                stats={"changed_dirs": [], "removed_dirs": [], "sidecar_dirty_dirs": []},
                trigger="sync:full",
                account_id=7,
                sidecar_full_library=True,
                debounce_seconds=1.0,
            )
            assert out["sidecar_mirror_triggered"] is True
            assert len(enqueued) == 1
            assert enqueued[0].sidecar_full_library is True
            assert enqueued[0].account_id == 7
            assert enqueued[0].debounce_seconds == 1.0
    finally:
        db.close()


def test_global_scheduler_pause_blocks_all_scheduled_business_jobs() -> None:
    from app.extensions.runtime import task_scheduler

    db = SessionLocal()
    try:
        quota_scheduler.save_quota_config(db, {"paused": True, "pause_reason": "test_pause"})
        db.commit()
        assert task_scheduler._skip_if_scheduler_paused("unit_test") is True

        # 确认核心定时任务在暂停态下直接短路，不进入业务执行
        with (
            patch.object(task_scheduler, "_run_drama_tasks_body") as m_drama,
            patch("app.services.subscriptions.run_due_douban_subscriptions") as m_sub,
            patch("app.services.dl302_strm.reconcile_orphan_strm_files") as m_reconcile,
            patch("app.services.offline_downloads.poll_offline_tasks") as m_offline,
            patch("app.services.cas_automation.run_cas_auto_reconcile") as m_cas,
        ):
            task_scheduler.run_drama_tasks()
            task_scheduler.run_subscriptions_auto_sync()
            task_scheduler.run_daily_strm_reconcile()
            task_scheduler.run_offline_download_poll()
            task_scheduler.run_cas_auto_reconcile_job()

            m_drama.assert_not_called()
            m_sub.assert_not_called()
            m_reconcile.assert_not_called()
            m_offline.assert_not_called()
            m_cas.assert_not_called()

        quota_scheduler.save_quota_config(db, {"paused": False, "pause_reason": ""})
        db.commit()
        assert task_scheduler._skip_if_scheduler_paused("unit_test") is False
    finally:
        db.close()
