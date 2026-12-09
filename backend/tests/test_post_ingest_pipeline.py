"""v2.50.0 Item 22 · P0: PostIngestPipeline 6 阶段防抖编排管线与兼容垫片永久回归测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.drive_account import DriveAccount


def _make_isolated_db(tmp_path: Path):
    db_file = tmp_path / "post_ingest_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    Base.metadata.create_all(engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


def test_post_ingest_debounce_coalescing_and_stats(monkeypatch):
    from app.services.background_jobs import background_job_manager
    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

    post_ingest_pipeline.reset_state()
    submitted: list[dict] = []

    def _fake_submit(namespace, fn, **kwargs):
        submitted.append({"namespace": namespace, "kwargs": kwargs})
        return {"job_id": f"job-{len(submitted)}", "status": "queued"}

    try:
        with patch.object(background_job_manager, "submit", side_effect=_fake_submit):
            r1 = post_ingest_pipeline.enqueue(
                PostIngestRequest(
                    account_id=1,
                    storage_kind="cloud",
                    changed_paths=["/影视/剧集/A/S01E01.mkv"],
                    trigger="organize",
                    want_strm=True,
                    want_sidecar=False,
                    want_nfo=False,
                    want_media_refresh=False,
                    want_cas=False,
                    want_prewarm=False,
                    debounce_seconds=30.0,
                )
            )
            r2 = post_ingest_pipeline.enqueue(
                PostIngestRequest(
                    account_id=1,
                    storage_kind="cloud",
                    changed_paths=["/影视/剧集/A/S01E02.mkv"],
                    removed_paths=["/影视/旧目录/old.mkv"],
                    trigger="drama_direct_save",
                    want_strm=False,
                    want_sidecar=True,
                    want_nfo=True,
                    want_media_refresh=True,
                    want_cas=True,
                    want_prewarm=True,
                    prewarm_urls=["http://127.0.0.1:5116/dl2/189/A/S01E02.mkv"],
                    debounce_seconds=30.0,
                )
            )
            r3 = post_ingest_pipeline.enqueue(
                PostIngestRequest(
                    account_id=2,
                    storage_kind="cloud",
                    changed_paths=["/影视/电影/B.mkv"],
                    trigger="file_manager",
                    debounce_seconds=30.0,
                )
            )

            assert r1["queued"] is True and r2["queued"] is True and r3["queued"] is True
            assert r1["key"] == "cloud:1" and r2["key"] == "cloud:1" and r3["key"] == "cloud:2"

            stats = post_ingest_pipeline.get_stats()
            assert stats["pending_count"] == 2
            assert stats["merged_events"] == 1
            batch1 = next(b for b in stats["pending_batches"] if b["key"] == "cloud:1")
            assert batch1["changed_count"] == 2
            assert batch1["removed_count"] == 1
            assert batch1["triggers"] == ["organize", "drama_direct_save"]

            flushed = post_ingest_pipeline.flush_now(key=("cloud", 1), sync=False)
            assert len(flushed) == 1
            assert len(submitted) == 1
            assert submitted[0]["namespace"] == "post_ingest"
            assert submitted[0]["kwargs"]["max_concurrency"] == 1

            # shutdown cancels remaining timers cleanly and blocks new enqueue
            post_ingest_pipeline.shutdown(wait_seconds=1.0)
            assert post_ingest_pipeline.get_stats()["pending_count"] == 0
            rejected = post_ingest_pipeline.enqueue(
                PostIngestRequest(account_id=3, changed_paths=["/x.mkv"])
            )
            assert rejected["queued"] is False
            assert rejected["reason"] == "shutting_down"
    finally:
        post_ingest_pipeline.reset_state()


def test_post_ingest_six_stage_dag_order_single_refresh_and_error_isolation(tmp_path: Path, monkeypatch):
    from app.services import cache_freshness_coordinator, cas_automation, dl302_settings, dl302_strm, media_sync_hooks
    from app.services.dl2_redirect_parts import prewarm as dl2_prewarm
    from app.services.dl302_strm_parts import media_refresh as strm_media_refresh
    from app.services.dl302_strm_parts import sidecar_mirror
    from app.services.media_post import nfo as media_nfo
    from app.services.media_post import refresh as media_post_refresh
    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

    post_ingest_pipeline.reset_state()
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        with SessionCls() as db:
            dl302_settings.update_dl302_setting(
                db,
                payload={
                    "strm_enabled": True,
                    "strm_mode": "independent",
                    "strm_layout": "account",
                    "strm_prefix_url": "http://127.0.0.1:5116",
                    "strm_mirror_sidecars": True,
                    "strm_auto_refresh_media": True,
                },
            )
            db.commit()

            call_order: list[str] = []

            def _fake_flush(account_id, *, source=""):
                call_order.append(f"flush:{account_id}:{source}")
                return ["/影视"]

            def _fake_strm(wdb, *, source="", skip_async_nfo_backfill=False, skip_post_hooks=False, **_kw):
                assert skip_async_nfo_backfill is True
                assert skip_post_hooks is True
                call_order.append("strm")
                return {
                    "ok": True,
                    "strm_root_dir": "/strm",
                    "added_files": 1,
                    "updated_files": 0,
                    "changed_dirs": ["189/ShowA/Season 01"],
                    "removed_dirs": [],
                    "sidecar_dirty_dirs": [],
                    "changed_urls": ["http://127.0.0.1:5116/dl2/189/ShowA/Season%2001/01.mkv"],
                    "all_urls": [],
                }

            def _fake_sidecar(**kwargs):
                call_order.append("sidecar")
                return {"ok": True, "mirrored_files": 1, "mirrored_dirs": ["189/ShowA/Season 01"]}

            def _fake_nfo(**kwargs):
                call_order.append("nfo")
                return {"ok": True, "skipped": False}

            refresh_calls: list[str] = []

            def _fake_dirty_refresh(wdb, *, root_dir, changed_dirs, removed_dirs=None, trigger="", **_kw):
                call_order.append("media_refresh")
                refresh_calls.append(f"dirty:{trigger}")
                return {"ok": True, "total": 1, "success": 1, "failed": 0}

            def _fake_all_refresh(*a, **kw):
                refresh_calls.append("all_enabled")
                return {"ok": True}

            def _fake_cas(account_id, *, dir_paths=None, file_paths=None, source="", db=None):
                call_order.append("cas")
                return {"submitted": True, "task_id": "cas-1"}

            def _fake_prewarm(targets, *, pacing_seconds=0.45, max_workers=1):
                call_order.append("prewarm")
                return len(targets)

            monkeypatch.setattr(cache_freshness_coordinator, "flush_dirty_dirs_now", _fake_flush)
            monkeypatch.setattr(dl302_strm, "maybe_auto_generate_dl302_strm", _fake_strm)
            monkeypatch.setattr(media_sync_hooks, "prune_dead_strm_scrape_items", lambda wdb: 0)
            monkeypatch.setattr(sidecar_mirror, "run_sidecar_mirror_once", _fake_sidecar)
            monkeypatch.setattr(media_nfo, "run_strm_nfo_backfill_sync", _fake_nfo)
            monkeypatch.setattr(strm_media_refresh, "refresh_media_for_strm_dirty_dirs", _fake_dirty_refresh)
            monkeypatch.setattr(media_post_refresh, "refresh_all_enabled", _fake_all_refresh)
            monkeypatch.setattr(cas_automation, "enqueue_cas_auto_paths_from_pipeline", _fake_cas)
            monkeypatch.setattr(dl2_prewarm, "is_dl2_enabled", lambda: True)
            monkeypatch.setattr(dl2_prewarm, "is_dl2_prewarm_enabled", lambda: True)
            monkeypatch.setattr(dl2_prewarm, "prewarm_dl2_targets_sync", _fake_prewarm)
            monkeypatch.setattr(
                "app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths",
                lambda *a, **kw: None,
            )

            res = post_ingest_pipeline.run_sync(
                PostIngestRequest(
                    account_id=7,
                    storage_kind="cloud",
                    changed_paths=["/影视/ShowA/Season 01/01.mkv"],
                    trigger="unit_dag",
                    want_strm=True,
                    want_sidecar=True,
                    want_nfo=True,
                    want_media_refresh=True,
                    want_cas=True,
                    want_prewarm=True,
                    force_prewarm_in_testing=True,
                ),
                db=db,
            )

            assert res["ok"] is True
            assert call_order == [
                "flush:7:post_ingest:unit_dag",
                "strm",
                "sidecar",
                "nfo",
                "media_refresh",
                "cas",
                "prewarm",
            ]
            # Strictly 1 local Emby/media refresh per DAG run
            assert refresh_calls == ["dirty:unit_dag"]

            # Stage exception isolation: sidecar raises -> nfo/media_refresh/cas/prewarm still execute!
            call_order.clear()
            refresh_calls.clear()
            monkeypatch.setattr(
                sidecar_mirror,
                "run_sidecar_mirror_once",
                lambda **kw: (_ for _ in ()).throw(RuntimeError("sidecar boom")),
            )
            res_err = post_ingest_pipeline.run_sync(
                PostIngestRequest(
                    account_id=7,
                    storage_kind="cloud",
                    changed_paths=["/影视/ShowA/Season 01/02.mkv"],
                    trigger="unit_iso",
                    force_prewarm_in_testing=True,
                ),
                db=db,
            )
            assert res_err["ok"] is False
            assert res_err["stages"]["sidecar"] == "failed"
            assert "sidecar boom" in res_err["errors"]["sidecar"]
            assert res_err["stages"]["nfo"] == "ok"
            assert res_err["stages"]["media_refresh"] == "ok"
            assert res_err["stages"]["cas"] == "ok"
            assert res_err["stages"]["prewarm"] == "ok"

            stats = post_ingest_pipeline.get_stats()
            assert stats["total_runs"] == 2
            assert stats["failed_stages"] == 1
            assert len(stats["recent_runs"]) == 2
            assert set(stats["stage_durations_ms"].keys()) == {
                "strm",
                "sidecar",
                "nfo",
                "media_refresh",
                "mediainfo_preprobe",
                "cas",
                "prewarm",
            }
    finally:
        post_ingest_pipeline.reset_state()
        engine.dispose()


def test_removed_executors_and_legacy_compat_shims(tmp_path: Path, monkeypatch):
    from app.services import cas_automation
    from app.services.dl302_strm_parts import media_refresh, sidecar_mirror
    from app.services.media_post import nfo as media_nfo
    from app.services.media_post import pipeline as media_pipeline
    from app.services.media_post import strm as media_strm
    from app.services.post_ingest_pipeline import post_ingest_pipeline

    # 1) Legacy standalone executors removed from sidecar_mirror & media_refresh
    assert not hasattr(sidecar_mirror, "_SIDECAR_MIRROR_EXECUTOR")
    assert not hasattr(media_refresh, "_MEDIA_REFRESH_EXECUTOR")

    # 2) Public sync helpers work and update status
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        with SessionCls() as db:
            sc_res = sidecar_mirror.run_sidecar_mirror_once(
                root_dir="/strm",
                dirty_dirs=set(),
                dry_run=True,
                db=db,
            )
            assert sc_res["skipped"] is True

            nfo_res = media_nfo.run_strm_nfo_backfill_sync(trigger="unit_test", db=db)
            assert nfo_res["ok"] is True
            assert nfo_res["skipped"] is True
            assert nfo_res["reason"] == "no_tmdb_api_key"

            # 3) cas_automation forwards want_cas=True only and preserves _BUSY_RETRY_COUNTS backoff
            post_ingest_pipeline.reset_state()
            cas_automation._SHUTTING_DOWN = False
            cas_automation.save_cas_automation_config(
                db,
                {
                    "enabled": True,
                    "event_trigger_enabled": True,
                    "debounce_seconds": 30,
                    "account_ids": [1],
                },
            )
            db.commit()

            captured_reqs = []
            monkeypatch.setattr(
                post_ingest_pipeline,
                "enqueue",
                lambda req: captured_reqs.append(req) or {"ok": True, "queued": True, "key": "cloud:1"},
            )
            q = cas_automation.enqueue_cas_auto_paths(1, dir_paths=["/影视/剧集/A"], source="drama", db=db)
            assert q["queued"] is True
            assert len(captured_reqs) == 1
            req = captured_reqs[0]
            assert req.want_cas is True
            assert req.want_strm is False
            assert req.want_sidecar is False
            assert req.want_nfo is False
            assert req.want_media_refresh is False
            assert req.want_prewarm is False

            # Busy retry backoff (30s -> 60s)
            cas_automation._BUSY_RETRY_COUNTS.clear()
            monkeypatch.setattr(
                cas_automation,
                "run_cas_automation_for_account",
                lambda *a, **kw: {"submitted": False, "reason": "write_lock_busy"},
            )
            r_busy1 = cas_automation.enqueue_cas_auto_paths_from_pipeline(1, dir_paths=["/影视/剧集/A"], db=db)
            assert r_busy1["requeued"] is True and r_busy1["requeue_delay"] == 30
            r_busy2 = cas_automation.enqueue_cas_auto_paths_from_pipeline(1, dir_paths=["/影视/剧集/A"], db=db)
            assert r_busy2["requeued"] is True and r_busy2["requeue_delay"] == 60
            cas_automation.shutdown_cas_automation()
            cas_automation._SHUTTING_DOWN = False
            cas_automation._BUSY_RETRY_COUNTS.clear()

            # 4) media_post/pipeline.py suppresses dl302_strm post hooks when refresh/nfo in actions
            from app.services import dl302_strm

            hook_states: list[dict] = []

            def _fake_gen_strm(wdb, log, **kwargs):
                hook_states.append(dict(getattr(dl302_strm._POST_HOOK_SUPPRESS_TLS, "state", None) or {}))
                return {"ok": True, "skipped": None, "mode": "auto", "files": 2}

            monkeypatch.setattr(media_strm, "generate_strm", _fake_gen_strm)
            monkeypatch.setattr(
                media_nfo,
                "write_nfo_for_items",
                lambda wdb, items, **kw: {"ok": True, "written": 1, "unchanged": 0, "skipped": 0, "failed": 0},
            )
            monkeypatch.setattr(
                "app.services.media_post.refresh.refresh_all_enabled",
                lambda wdb, **kw: {"ok": True, "total": 1, "success": 1, "failed": 0, "targets": []},
            )
            monkeypatch.setattr(
                "app.services.media_post.notify.notify_run",
                lambda wdb, **kw: {"ok": True, "sent": 1},
            )
            task = SimpleNamespace(name="T", post_actions_json=json.dumps(["strm", "nfo", "refresh", "notify"]))
            item = SimpleNamespace(status="applied", origin_path="/待整理/a.mkv", target_dir="/影视/a")
            p_res = media_pipeline.run_post_actions(db, task=task, run=None, items=[item], log=[])
            assert p_res["ok"] is True
            assert hook_states == [{"skip_nfo": True, "skip_refresh": True, "skip_all": False}]
            assert "strm" in p_res and "nfo" in p_res and "refresh" in p_res and "notify" in p_res
    finally:
        post_ingest_pipeline.reset_state()
        engine.dispose()


def test_incremental_ops_enqueues_post_ingest_with_account_id(tmp_path: Path, monkeypatch):
    from app.services import dl302_settings, dl302_strm
    from app.services.dl302_strm_parts import sidecar_mirror
    from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp, apply_incremental_strm_ops
    from app.services.post_ingest_pipeline import post_ingest_pipeline

    post_ingest_pipeline.reset_state()
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        strm_root = tmp_path / "strm_root"
        strm_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(
            "app.services.dl302_strm_parts.incremental_ops.validate_strm_root_path",
            lambda p: str(p),
        )
        monkeypatch.setattr(dl302_strm, "validate_strm_root_path", lambda p: str(p), raising=False)
        monkeypatch.setattr(sidecar_mirror, "validate_strm_root_path", lambda p: str(p))

        with SessionCls() as db:
            dl302_settings.update_dl302_setting(
                db,
                payload={
                    "strm_enabled": True,
                    "strm_mode": "independent",
                    "strm_layout": "account",
                    "strm_prefix_url": "http://127.0.0.1:5116",
                    "strm_mirror_sidecars": True,
                    "strm_auto_refresh_media": True,
                },
            )
            st = dl302_settings.get_or_create_dl302_setting(db)
            kv = dl302_settings.parse_dl302_config_kv(st.config_kv)
            kv["StrmRootDir"] = str(strm_root)
            st.config_kv = dl302_settings.serialize_dl302_config_kv(kv)
            acc = DriveAccount(
                name="my115",
                drive_type="115",
                cookie="UID=1;CID=2;SEID=3",
                config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "strm_scan_path": "/影视"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)

            enqueued = []
            monkeypatch.setattr(
                post_ingest_pipeline,
                "enqueue",
                lambda req: enqueued.append(req) or {"ok": True, "queued": True, "key": f"cloud:{req.account_id}"},
            )

            res = apply_incremental_strm_ops(
                db,
                account=acc,
                ops=[
                    IncrementalStrmOp(
                        op="upsert",
                        full_path="/影视/ShowA/S01E01.mkv",
                        is_dir=False,
                        fid="101",
                        pick_code="pc101",
                    )
                ],
                trigger="115_life_delta",
            )
            assert res["applied"] is True
            assert res["added"] == 1
            assert len(enqueued) == 1
            req = enqueued[0]
            assert req.account_id == int(acc.id)
            assert req.want_strm is False
            assert req.want_sidecar is True
            assert req.want_media_refresh is True
            assert "my115/ShowA" in req.changed_dirs
    finally:
        post_ingest_pipeline.reset_state()
        engine.dispose()


def test_stage1_pre_strm_lsdir_refresh_does_not_hold_db_session(tmp_path: Path, monkeypatch):
    from contextlib import contextmanager

    from app.services import cache_freshness_coordinator, dl302_settings, dl302_strm, media_sync_hooks, post_ingest_pipeline as pip_mod
    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

    post_ingest_pipeline.reset_state()
    engine, SessionCls = _make_isolated_db(tmp_path)
    try:
        with SessionCls() as setup_db:
            dl302_settings.update_dl302_setting(
                setup_db,
                payload={
                    "strm_enabled": True,
                    "strm_mode": "independent",
                    "strm_layout": "account",
                    "strm_prefix_url": "http://127.0.0.1:5116",
                },
            )
            setup_db.commit()

        active_sessions = {"count": 0}
        events: list[tuple[str, int]] = []

        @contextmanager
        def _tracked_session_scope(*args, **kwargs):
            _ = (args, kwargs)
            active_sessions["count"] += 1
            events.append(("session_enter", active_sessions["count"]))
            s = SessionCls()
            try:
                yield s
            finally:
                s.close()
                active_sessions["count"] -= 1
                events.append(("session_exit", active_sessions["count"]))

        def _fake_refresh_lsdir(account_id, **kwargs):
            events.append(("refresh_lsdir", active_sessions["count"]))
            assert active_sessions["count"] == 0, "DB session must be closed before refresh_drive_account_lsdir_paths!"

        def _fake_strm(wdb, **kwargs):
            events.append(("maybe_auto_strm", active_sessions["count"]))
            assert active_sessions["count"] == 1
            return {
                "ok": True,
                "strm_root_dir": "/strm",
                "added_files": 0,
                "updated_files": 0,
                "changed_dirs": [],
                "removed_dirs": [],
                "sidecar_dirty_dirs": [],
                "changed_urls": [],
                "all_urls": [],
            }

        monkeypatch.setattr(pip_mod, "session_scope", _tracked_session_scope)
        monkeypatch.setattr(cache_freshness_coordinator, "flush_dirty_dirs_now", lambda *a, **kw: [])
        monkeypatch.setattr("app.services.drive_account_lsdir_scan.refresh_drive_account_lsdir_paths", _fake_refresh_lsdir)
        monkeypatch.setattr(dl302_strm, "maybe_auto_generate_dl302_strm", _fake_strm)
        monkeypatch.setattr(media_sync_hooks, "prune_dead_strm_scrape_items", lambda wdb: 0)

        res = post_ingest_pipeline.run_sync(
            PostIngestRequest(
                account_id=7,
                storage_kind="cloud",
                changed_paths=["/影视/ShowA/S01E01.mkv"],
                trigger="gate2_repair",
                want_strm=True,
                want_sidecar=False,
                want_nfo=False,
                want_media_refresh=False,
                want_cas=False,
                want_prewarm=False,
            ),
            db=None,
        )
        assert res["ok"] is True
        assert active_sessions["count"] == 0
        assert ("refresh_lsdir", 0) in events
        assert ("maybe_auto_strm", 1) in events
    finally:
        post_ingest_pipeline.reset_state()
        engine.dispose()
