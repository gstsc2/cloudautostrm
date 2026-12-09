"""v2.58.3 增量审计 Batch P0（4 项 Blocker）真实链路隔离库回归测试。

覆盖：
1. F-B01: 经真实 tmdb_cache 注入 TMDB 429 / 503 / CircuitOpenError / 刷新锁忙，验证：
   - identify._fetch_details_with_status 返回 had_error=True，不放掉 [tmdb=ID] 硬锁；
   - scraper._scrape_single 与 batch_engine.process_work_group 保留原 tmdb_id、不清空也不覆写本地 NFO；
   - batch_engine 对 429 触发 pacer.notify_rate_limited 且不缓存伪 404 至 detail_mem_cache。
2. F-B02: preview_ai_fallback(item_ids=...)、apply_ai_fallback_approvals 与 _apply_outcomes_to_db
   严格保护 locked=True 条目与隐藏/备份目录，绝不覆写 media_type/tmdb_id/title/year 或反向解锁。
3. F-B03: 调用方存在未 flush 脏对象时，并发锁冲突调用 tmdb_search_cache 与 identify_cache 不触发
   PendingRollbackError 也不丢行；identify_cache 内存命中遇锁错不误删内存缓存；ai-preview
   LLM HTTP 阶段不持 DB 连接且受全局并发上限保护。
4. F-B04: refresh_tmdb_detail_sync 首次锁冲突重试后 DB payload_json 完整留存且刷新锁释放，
   且绝不提前提交或回滚调用方未提交行。
"""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from typing import Any

from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.db.base import Base
import app.models  # noqa: F401
from app.models.identify_cache import IdentifyCache
from app.models.strm_scrape import StrmScrapeItem
from app.models.tmdb_media_cache import TMDBMediaCache
from app.models.tmdb_setting import TMDBSetting
from app.services import tmdb_cache, tmdb_search_cache
from app.services.monitor_organize import ai_provider, identify, identify_cache
from app.services.outbound_probe_coordinator import CircuitOpenError, outbound_probe_coordinator
from app.services.strm_scrape import ai_assist, batch_engine, scraper
from app.thirdparty.tmdb_client import TmdbUpstreamError


def _make_file_db(tmp_path: Path, name: str):
    db_path = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 1.0},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    return engine, SessionCls


def _seed_tmdb_setting(SessionCls: sessionmaker) -> None:
    with SessionCls() as db:
        db.add(
            TMDBSetting(
                id=1,
                config_json=json.dumps(
                    {"api_key": "fake-tmdb-key", "language": "zh-CN", "poster_language": "zh-CN"},
                    ensure_ascii=False,
                ),
            )
        )
        db.commit()


# ---------------------------------------------------------------------------
# 1. [F-B01] 经真实 tmdb_cache 注入 429 / 503 / 熔断冷却，绝不误判为 404
# ---------------------------------------------------------------------------


def test_fb01_real_tmdb_cache_429_503_circuit_never_treated_as_404(tmp_path: Path, monkeypatch):
    engine, SessionCls = _make_file_db(tmp_path, "fb01.db")
    try:
        _seed_tmdb_setting(SessionCls)
        outbound_probe_coordinator.reset_all()

        # 创建本地 .strm 与已有有效 movie.nfo（验证 429/503/熔断期间绝不覆写）
        strm_root = tmp_path / "strm"
        movie_dir = strm_root / "115" / "电影" / "无间道 (2002)"
        movie_dir.mkdir(parents=True, exist_ok=True)
        strm_file = movie_dir / "无间道.2002.strm"
        strm_file.write_text("http://127.0.0.1/dl2/1", encoding="utf-8")
        nfo_file = movie_dir / "movie.nfo"
        orig_nfo = "<movie><title>无间道</title><tmdbid>10775</tmdbid></movie>"
        nfo_file.write_text(orig_nfo, encoding="utf-8")

        with SessionCls() as db:
            item_single = StrmScrapeItem(
                rel_path="115/电影/无间道 (2002)/无间道.2002.strm",
                dir_rel="115/电影/无间道 (2002)",
                file_name="无间道.2002.strm",
                media_type="movie",
                title="无间道",
                year=2002,
                tmdb_id=10775,
                status="scraped",
                has_nfo=True,
                locked=False,
            )
            db.add(item_single)
            db.commit()
            single_id = int(item_single.id)

        # 注入 3 种瞬态上游错误（不 mock tmdb_cache，直接注入底层 _fetch_tmdb_detail_raw）
        scenarios = [
            ("429", TmdbUpstreamError(status_code=429, retry_after_seconds=60.0, message="HTTP 429 Too Many Requests")),
            ("503", TmdbUpstreamError(status_code=503, message="HTTP 503 Service Unavailable")),
            ("circuit", CircuitOpenError("tmdb", 60.0, "HTTP 429 rate limited")),
        ]

        for idx, (label, exc_obj) in enumerate(scenarios):
            outbound_probe_coordinator.reset_all()
            tid = 10775 + idx

            def _raise_upstream(*_a, _exc=exc_obj, **_kw):
                raise _exc

            monkeypatch.setattr(tmdb_cache, "_fetch_tmdb_detail_raw", _raise_upstream)

            # 1a) identify._fetch_details_with_status 必须返回 had_error=True，且 [tmdb=ID] 硬锁不被放掉
            with SessionCls() as db:
                configured, det, had_err = identify._fetch_details_with_status(db, media_type="movie", tmdb_id=tid)
                assert configured is True, label
                assert det is None, label
                assert had_err is True, f"{label} 必须标记 had_error=True"

                res_id = identify.identify_file(
                    db,
                    file_name=f"无间道.2002.[tmdb={tid}].strm",
                    use_tmdb=True,
                    ai_enabled=False,
                )
                assert res_id.tmdb_id == str(tid), f"{label} 期间严禁放掉显式 [tmdb={tid}] 硬锁"

            # 1b) scraper._scrape_single 走真实 get_tmdb_detail_cached，必须保留原 tmdb_id 且不覆写 NFO
            with SessionCls() as db:
                row = db.get(StrmScrapeItem, single_id)
                assert row is not None
                row.tmdb_id = tid
                row.status = "scraped"
                row.error = None
                db.commit()

                outcome = scraper._scrape_single(
                    db,
                    row,
                    root=strm_root,
                    mode="overwrite",
                    download_images=False,
                )
                db.commit()
                assert outcome == "failed", label
                assert row.status == "failed", label
                assert row.tmdb_id == tid, f"{label} 期间 _scrape_single 严禁清空 tmdb_id"
                assert nfo_file.read_text(encoding="utf-8") == orig_nfo, f"{label} 严禁覆写本地 NFO"

            # 1c) batch_engine.process_work_group 走真实 get_tmdb_detail_cached
            detail_mem_cache: dict[tuple[str, int], tuple[bool, dict[str, Any] | None]] = {}
            pacer = batch_engine.AdaptiveTmdbPacer(qps=10.0)
            pacer.effective_qps = 5.0  # 降速态用于检测误调 notify_success
            snap = batch_engine.ScrapeItemSnap(
                id=single_id,
                rel_path="115/电影/无间道 (2002)/无间道.2002.strm",
                file_name="无间道.2002.strm",
                dir_rel="115/电影/无间道 (2002)",
                media_type="movie",
                title="无间道",
                year=2002,
                season=None,
                episode=None,
                tmdb_id=tid,
                poster_path=None,
                status="scraped",
                locked=False,
                has_nfo=True,
                has_poster=False,
            )
            grp = batch_engine.WorkGroup(
                key="movie:115/电影/无间道 (2002)",
                kind="movie",
                show_dir_rel="115/电影/无间道 (2002)",
                items=[snap],
            )
            res_batch = batch_engine.process_work_group(
                grp,
                root=strm_root,
                mode="overwrite",
                download_images=False,
                download_episode_thumbs=False,
                pacer=pacer,
                shared_lock=threading.Lock(),
                detail_mem_cache=detail_mem_cache,
                artwork_done_dirs=set(),
                tvshow_written_dirs=set(),
                sibling_tmdb_by_dir={},
                global_words=None,
                stop_event=threading.Event(),
                session_factory=SessionCls,
                caller_db=None,
                get_detail_fn=tmdb_cache.get_tmdb_detail_cached,
                check_nfo_poster_fn=lambda _r, _p, _m: (True, False),
            )
            assert len(res_batch["outcomes"]) == 1
            out = res_batch["outcomes"][0]
            assert out.status == "failed", label
            assert out.clear_tmdb_id is False, f"{label} 严禁清 tmdb_id"
            assert out.tmdb_id == tid, f"{label} 必须保留原 tmdb_id"
            assert ("movie", tid) not in detail_mem_cache, f"{label} 严禁将伪 404 写入 detail_mem_cache"
            assert nfo_file.read_text(encoding="utf-8") == orig_nfo
            if label in ("429", "circuit"):
                assert pacer.rate_limited_events >= 1, f"{label} 必须触发 pacer.notify_rate_limited"
                assert pacer._clean_streak == 0, f"{label} 严禁触发 pacer.notify_success"

        # 1d) 对照：真正 HTTP 404（_fetch_tmdb_detail_raw 返回 None 且无异常）仍判定 not_found 并允许回退
        outbound_probe_coordinator.reset_all()
        monkeypatch.setattr(tmdb_cache, "_fetch_tmdb_detail_raw", lambda *_a, **_kw: (None, [], []))
        with SessionCls() as db:
            configured, det, had_err = identify._fetch_details_with_status(db, media_type="movie", tmdb_id=9999991)
            assert configured is True
            assert det is None
            assert had_err is False
    finally:
        outbound_probe_coordinator.reset_all()
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. [F-B02] preview_ai_fallback / apply_ai_fallback_approvals / _apply_outcomes_to_db 锁定保护
# ---------------------------------------------------------------------------


def test_fb02_locked_and_hidden_items_strictly_protected(tmp_path: Path, monkeypatch):
    engine, SessionCls = _make_file_db(tmp_path, "fb02.db")
    try:
        with SessionCls() as db:
            locked_item = StrmScrapeItem(
                rel_path="115/电影/已锁影片/已锁影片.strm",
                dir_rel="115/电影/已锁影片",
                file_name="已锁影片.strm",
                media_type="movie",
                title="原始锁定标题",
                year=2020,
                tmdb_id=10001,
                status="scraped",
                has_nfo=True,
                locked=True,
            )
            hidden_item = StrmScrapeItem(
                rel_path=".hidden/秘密.strm",
                dir_rel=".hidden",
                file_name="秘密.strm",
                media_type="movie",
                title="隐藏文件",
                tmdb_id=None,
                status="doubt",
                locked=False,
            )
            backup_item = StrmScrapeItem(
                rel_path="_artifacts-backup/备份.strm",
                dir_rel="_artifacts-backup",
                file_name="备份.strm",
                media_type="movie",
                title="备份文件",
                tmdb_id=None,
                status="doubt",
                locked=False,
            )
            normal_item = StrmScrapeItem(
                rel_path="115/电影/待补全/待补全.strm",
                dir_rel="115/电影/待补全",
                file_name="待补全.strm",
                media_type="movie",
                title="待补全",
                tmdb_id=None,
                status="doubt",
                locked=False,
            )
            db.add_all([locked_item, hidden_item, backup_item, normal_item])
            db.commit()
            locked_id = int(locked_item.id)
            hidden_id = int(hidden_item.id)
            backup_id = int(backup_item.id)
            normal_id = int(normal_item.id)

        # 2a) preview_ai_fallback 显式传入已锁定条目 item_ids 时也必须过滤 locked=True
        monkeypatch.setattr(
            ai_provider,
            "load_ai_config",
            lambda _db=None: ai_provider.AIConfig(
                enabled=True, base_url="https://ai.example/v1", model="test-model", api_key="sk-x"
            ),
        )
        prev = ai_assist.preview_ai_fallback(
            session_factory=SessionCls,
            item_ids=[locked_id, hidden_id, backup_id],
        )
        assert prev["total_works"] == 0
        assert prev["skipped_locked"] == 1
        assert prev["items"] == []

        # 2b) apply_ai_fallback_approvals 试图覆盖 locked_item（含 lock=False 反向解锁）与隐藏/备份目录
        with SessionCls() as db:
            res_apply = ai_assist.apply_ai_fallback_approvals(
                db,
                approvals=[
                    {
                        "item_ids": [locked_id, hidden_id, backup_id, normal_id],
                        "media_type": "tv",
                        "tmdb_id": 88888,
                        "title": "恶意篡改标题",
                        "year": 2025,
                        "lock": False,
                        "source": "ai_hit",
                    }
                ],
                missed_item_ids=[locked_id, hidden_id],
                start_scrape=False,
            )
            db.commit()

            assert res_apply["applied_items"] == 1
            assert res_apply["item_ids"] == [normal_id]
            assert res_apply["skipped_locked"] == 1
            assert res_apply["marked_missed"] == 0

            locked_after = db.get(StrmScrapeItem, locked_id)
            hidden_after = db.get(StrmScrapeItem, hidden_id)
            backup_after = db.get(StrmScrapeItem, backup_id)
            normal_after = db.get(StrmScrapeItem, normal_id)
            assert locked_after is not None
            assert locked_after.locked is True
            assert locked_after.media_type == "movie"
            assert locked_after.tmdb_id == 10001
            assert locked_after.title == "原始锁定标题"
            assert locked_after.year == 2020
            assert hidden_after is not None and hidden_after.tmdb_id is None
            assert backup_after is not None and backup_after.tmdb_id is None
            assert normal_after is not None and normal_after.tmdb_id == 88888 and normal_after.media_type == "tv"

        # 2c) scraper._apply_outcomes_to_db 严禁覆盖 locked=True 的 media_type 与 tmdb_id
        with SessionCls() as db:
            locked_row = db.get(StrmScrapeItem, locked_id)
            assert locked_row is not None
            scraper._apply_outcomes_to_db(
                db,
                {locked_id: locked_row},
                [
                    batch_engine.ScrapeItemOutcome(
                        item_id=locked_id,
                        rel_path=locked_row.rel_path,
                        outcome="scraped",
                        status="scraped",
                        media_type="tv",
                        tmdb_id=99999,
                        title="试图覆写标题",
                        year=2026,
                    )
                ],
            )
            refreshed = db.get(StrmScrapeItem, locked_id)
            assert refreshed is not None
            assert refreshed.locked is True
            assert refreshed.media_type == "movie"
            assert refreshed.tmdb_id == 10001
            assert refreshed.title == "原始锁定标题"
            assert refreshed.year == 2020
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 3. [F-B03] 脏对象外层会话零毒化 + identify_cache 内存保活 + ai-preview 零长连接与限流
# ---------------------------------------------------------------------------


def test_fb03_cache_lock_isolation_and_ai_preview_short_session(tmp_path: Path, monkeypatch):
    engine, SessionCls = _make_file_db(tmp_path, "fb03.db")
    try:
        # 3a) 调用方 Session 带未 flush 脏对象，在外部连接持有 SQLite 写锁冲突时调 tmdb_search_cache
        #     严禁导致调用方 PendingRollbackError 或丢行
        holder_conn = engine.raw_connection()
        try:
            holder_conn.execute("BEGIN IMMEDIATE")
            with SessionCls() as caller_db:
                dirty_item = StrmScrapeItem(
                    rel_path="115/电影/脏对象/脏对象.strm",
                    dir_rel="115/电影/脏对象",
                    file_name="脏对象.strm",
                    media_type="movie",
                    title="未提交业务行",
                    status="pending",
                    locked=False,
                )
                caller_db.add(dirty_item)
                # 未 flush，在写锁冲突下调用 put_cached_search
                put_res = tmdb_search_cache.put_cached_search(
                    caller_db,
                    language="zh-CN",
                    media_type="movie",
                    query="锁冲突测试片",
                    year="2024",
                    results=[{"id": 12345, "title": "锁冲突测试片"}],
                )
                assert put_res is None
                # 同样测试 save_identify_cache 失败时不毒化 caller_db 且不污染内存缓存
                ck = identify_cache.build_identify_cache_key(title="锁冲突测试片", media_type="movie", year=2024, season=None)
                identify_cache.clear_memory_cache()
                ic_res = identify_cache.save_identify_cache(
                    caller_db,
                    cache_key=ck,
                    media_type="movie",
                    title="锁冲突测试片",
                    year=2024,
                    tmdb_id="12345",
                    season=None,
                    stage="tmdb",
                    confidence=0.9,
                )
                assert ic_res is None
                assert identify_cache._mem_get(ck) is None

                assert caller_db.is_active is True
                holder_conn.rollback()
                # 释放锁后调用方 commit 必须成功且不丢脏行
                caller_db.commit()
                dirty_id = int(dirty_item.id)
        finally:
            try:
                holder_conn.rollback()
            except Exception:
                pass
            holder_conn.close()

        with SessionCls() as check_db:
            persisted = check_db.get(StrmScrapeItem, dirty_id)
            assert persisted is not None and persisted.title == "未提交业务行"

        # 3b) identify_cache 写入提交成功后进内存缓存；再次命中遇写锁冲突时绝不误删内存缓存
        ck_ok = identify_cache.build_identify_cache_key(title="内存保活测试片", media_type="movie", year=2023, season=None)
        identify_cache.clear_memory_cache()
        with SessionCls() as db:
            saved = identify_cache.save_identify_cache(
                db,
                cache_key=ck_ok,
                media_type="movie",
                title="内存保活测试片",
                year=2023,
                tmdb_id="54321",
                season=None,
                stage="tmdb",
                confidence=0.95,
            )
            assert saved is not None
            assert identify_cache._mem_get(ck_ok) is not None

        holder_conn2 = engine.raw_connection()
        try:
            holder_conn2.execute("BEGIN IMMEDIATE")
            with SessionCls() as db:
                hit = identify_cache.lookup_identify_cache(db, cache_key=ck_ok)
                assert hit is not None
                assert hit.source == "memory"
                assert hit.tmdb_id == "54321"
                # 锁冲突未误删有效内存缓存
                assert identify_cache._mem_get(ck_ok) is not None
        finally:
            try:
                holder_conn2.rollback()
            except Exception:
                pass
            holder_conn2.close()

        # 3c) ai_assist.preview_ai_fallback 在 LLM HTTP 期间不持有 DB 会话，且并发超限时快速返回 busy
        active_sessions = {"count": 0, "during_llm": -1}

        class _TrackedSession:
            def __init__(self) -> None:
                self._inner = SessionCls()
                active_sessions["count"] += 1

            def __enter__(self) -> Session:
                return self._inner

            def __exit__(self, exc_type, exc, tb) -> None:
                try:
                    self._inner.close()
                finally:
                    active_sessions["count"] -= 1

        with SessionCls() as db:
            db.add(
                StrmScrapeItem(
                    rel_path="115/电视剧/未知剧/未知剧.S01E01.strm",
                    dir_rel="115/电视剧/未知剧",
                    file_name="未知剧.S01E01.strm",
                    media_type="tv",
                    title="未知剧",
                    status="doubt",
                    locked=False,
                )
            )
            db.commit()

        monkeypatch.setattr(
            ai_provider,
            "load_ai_config",
            lambda _db=None: ai_provider.AIConfig(
                enabled=True, base_url="https://ai.example/v1", model="test-model", api_key="sk-x"
            ),
        )
        monkeypatch.setattr(identify, "tmdb_search", lambda *_a, **_kw: (True, [], 1, 1, 0))

        def _fake_llm(**_kw):
            active_sessions["during_llm"] = active_sessions["count"]
            return None

        monkeypatch.setattr(ai_provider, "identify_with_ai", _fake_llm)
        prev_res = ai_assist.preview_ai_fallback(session_factory=_TrackedSession, max_works=5)
        assert prev_res["ok"] is True
        assert active_sessions["during_llm"] == 0, f"LLM HTTP 期间严禁持有 DB 连接，当前={active_sessions['during_llm']}"

        # 并发信号量占满时快速返回 ok=False 提示忙
        assert ai_assist._AI_PREVIEW_SEM.acquire(blocking=False)
        assert ai_assist._AI_PREVIEW_SEM.acquire(blocking=False)
        try:
            busy_res = ai_assist.preview_ai_fallback(session_factory=SessionCls, max_works=5)
            assert busy_res["ok"] is False
            assert "正在进行" in busy_res["message"]
        finally:
            ai_assist._AI_PREVIEW_SEM.release()
            ai_assist._AI_PREVIEW_SEM.release()
    finally:
        identify_cache.clear_memory_cache()
        engine.dispose()


# ---------------------------------------------------------------------------
# 4. [F-B04] refresh_tmdb_detail_sync 锁重试不自擦除 payload_json 且不劫持调用方事务
# ---------------------------------------------------------------------------


def test_fb04_refresh_tmdb_detail_sync_retry_preserves_payload_and_caller_tx(tmp_path: Path, monkeypatch):
    engine, SessionCls = _make_file_db(tmp_path, "fb04.db")
    try:
        _seed_tmdb_setting(SessionCls)
        outbound_probe_coordinator.reset_all()

        fake_payload = {
            "id": 778899,
            "title": "重试保活电影",
            "original_title": "Retry Movie",
            "release_date": "2024-05-01",
            "poster_path": "/retry.jpg",
            "status": "Released",
            "vote_average": 8.4,
            "vote_count": 321,
        }
        monkeypatch.setattr(
            tmdb_cache,
            "_fetch_tmdb_detail",
            lambda *_a, **_kw: (fake_payload, [], []),
        )

        # 注入写回阶段首次锁冲突（OperationalError: database is locked），第二次成功
        from app.db import session as db_session_mod

        orig_with_db_retry = db_session_mod.with_db_retry
        injected = {"write_detail_locked_once": False}

        def _flaky_with_db_retry(db_arg, fn, **kw):
            if kw.get("action") == "write_detail":
                def _wrapped():
                    if not injected["write_detail_locked_once"]:
                        injected["write_detail_locked_once"] = True
                        raise OperationalError("UPDATE tmdb_media_cache", {}, Exception("database is locked"))
                    return fn()

                kw = dict(kw)
                kw["base_delay"] = 0.05
                return orig_with_db_retry(db_arg, _wrapped, **kw)
            return orig_with_db_retry(db_arg, fn, **kw)

        monkeypatch.setattr(db_session_mod, "with_db_retry", _flaky_with_db_retry)

        # 调用方在事务中已有未提交业务行，调用 refresh_tmdb_detail_sync 后再回滚调用方事务：
        # 1) refresh_tmdb_detail_sync 严禁提前提交调用方行；
        # 2) 重试成功后 DB 中 payload_json 完整留存且 refresh_in_progress=False。
        with SessionCls() as caller_db:
            uncommitted = StrmScrapeItem(
                rel_path="115/电影/未提交回滚测试/a.strm",
                dir_rel="115/电影/未提交回滚测试",
                file_name="a.strm",
                media_type="movie",
                title="应被调用方回滚的行",
                status="pending",
                locked=False,
            )
            caller_db.add(uncommitted)

            row, details, _uw, _ew = tmdb_cache.refresh_tmdb_detail_sync(
                caller_db,
                media_type="movie",
                tmdb_id=778899,
                language="zh-CN",
                poster_language="zh-CN",
                force=True,
            )
            assert injected["write_detail_locked_once"] is True
            assert details is not None and details["id"] == 778899
            assert row is not None and row.payload_json is not None

            # 此时调用方回滚，其先前 add 的 uncommitted 行必须被正确回滚，不能被 refresh 提前提交
            caller_db.rollback()

        with SessionCls() as verify_db:
            assert (
                verify_db.scalars(
                    select(StrmScrapeItem).where(StrmScrapeItem.rel_path == "115/电影/未提交回滚测试/a.strm")
                ).first()
                is None
            ), "refresh_tmdb_detail_sync 严禁提前提交调用方未提交行"
            cached = verify_db.scalars(
                select(TMDBMediaCache).where(
                    TMDBMediaCache.media_type == "movie",
                    TMDBMediaCache.tmdb_id == 778899,
                )
            ).first()
            assert cached is not None
            assert cached.refresh_in_progress is False
            assert cached.refresh_started_at is None
            assert cached.display_title == "重试保活电影"
            assert cached.payload_json is not None
            assert json.loads(cached.payload_json)["id"] == 778899

        # 补充验证：refresh_tmdb_detail_sync 遇到上游 503 异常时也绝不回滚调用方未提交行
        monkeypatch.setattr(
            tmdb_cache,
            "_fetch_tmdb_detail",
            lambda *_a, **_kw: (_ for _ in ()).throw(TmdbUpstreamError(status_code=503, message="HTTP 503")),
        )
        with SessionCls() as caller_db2:
            keep_item = StrmScrapeItem(
                rel_path="115/电影/上游报错不抹除调用方/b.strm",
                dir_rel="115/电影/上游报错不抹除调用方",
                file_name="b.strm",
                media_type="movie",
                title="调用方应成功落盘的行",
                status="pending",
                locked=False,
            )
            caller_db2.add(keep_item)
            err_row, err_det, _uw, _ew = tmdb_cache.refresh_tmdb_detail_sync(
                caller_db2,
                media_type="movie",
                tmdb_id=778900,
                language="zh-CN",
                poster_language="zh-CN",
                force=True,
            )
            assert err_det is None
            status, _err_msg, _exc = tmdb_cache.classify_tmdb_detail_result(True, err_det, err_row)
            assert status == "upstream_error"
            assert caller_db2.is_active is True
            caller_db2.commit()

        with SessionCls() as verify_db2:
            persisted_b = verify_db2.scalars(
                select(StrmScrapeItem).where(StrmScrapeItem.rel_path == "115/电影/上游报错不抹除调用方/b.strm")
            ).first()
            assert persisted_b is not None and persisted_b.title == "调用方应成功落盘的行"
    finally:
        outbound_probe_coordinator.reset_all()
        engine.dispose()


# ---------------------------------------------------------------------------
# 5. [P0-R1] POST /api/tmdb/cache/refresh 同步刷新不因 detached row 抛 InvalidRequestError
# ---------------------------------------------------------------------------


def test_p0_r1_post_tmdb_cache_refresh_sync_no_detached_refresh_error(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from app.api.routes import tmdb_cache as tmdb_cache_route
    from app.core.deps import CurrentUser
    from app.core.permissions import TASK_WRITE
    from app.models.user import User

    engine, SessionCls = _make_file_db(tmp_path, "p0_r1.db")
    try:
        _seed_tmdb_setting(SessionCls)
        outbound_probe_coordinator.reset_all()

        with SessionCls() as db:
            u = User(username="p0r1admin", email="p0r1@example.com", hashed_password="x", is_active=True)
            db.add(u)
            db.commit()
            user_id = int(u.id)

        fake_det = {
            "id": 665544,
            "title": "同步刷新不报错",
            "original_title": "Sync Refresh OK",
            "release_date": "2025-03-10",
            "poster_path": "/sync.jpg",
            "status": "Released",
            "vote_average": 7.9,
            "vote_count": 100,
        }
        monkeypatch.setattr(tmdb_cache, "_fetch_tmdb_detail", lambda *_a, **_kw: (fake_det, [], []))

        fake_req = SimpleNamespace(
            headers={"user-agent": "pytest-p0r1"},
            client=SimpleNamespace(host="127.0.0.1"),
        )
        current = CurrentUser(
            user=SimpleNamespace(id=user_id, username="p0r1admin", is_active=True, role="admin"),
            roles=["admin"],
            permissions={TASK_WRITE},
        )

        with SessionCls() as db:
            out = tmdb_cache_route.post_tmdb_cache_refresh(
                request=fake_req,  # type: ignore[arg-type]
                payload=tmdb_cache_route.TMDBCacheRefreshIn(
                    media_type="movie",
                    tmdb_id=665544,
                    force=True,
                    async_refresh=False,
                ),
                current=current,
                db=db,
            )
            assert isinstance(out, tmdb_cache_route.TMDBCacheRefreshOut)
            assert out.queued is False
            assert out.status.configured is True
            assert out.status.exists is True
            assert out.status.display_title == "同步刷新不报错"
            assert out.status.fail_count == 0
    finally:
        outbound_probe_coordinator.reset_all()
        engine.dispose()


# ---------------------------------------------------------------------------
# 6. [P0-R2] SQLite 调用方已 flush() 持写锁时，同线程调缓存/TMDB 零自死锁且正常返回 details
# ---------------------------------------------------------------------------


def test_p0_r2_sqlite_flushed_write_lock_no_same_thread_self_deadlock(tmp_path: Path, monkeypatch):
    from sqlalchemy import text

    from app.db.session import sqlite_session_holds_write_lock

    db_path = tmp_path / "p0_r2.db"
    # 显式设 timeout=5.0：若存在同线程自死锁，单次写入必卡满 >=5s；修复后全程应 <1s
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 5.0},
        poolclass=NullPool,
        future=True,
    )
    try:
        with engine.begin() as conn:
            conn.execute(text("PRAGMA journal_mode=WAL"))
        Base.metadata.create_all(bind=engine)
        SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

        _seed_tmdb_setting(SessionCls)
        outbound_probe_coordinator.reset_all()
        identify_cache.clear_memory_cache()

        # 预置 1 条已有搜索缓存和识别缓存，验证持写锁期间 WAL 只读查询同样 0ms 命中
        with SessionCls() as seed_db:
            assert tmdb_search_cache.put_cached_search(
                seed_db,
                language="zh-CN",
                media_type="movie",
                query="预置检索片",
                year="2024",
                results=[{"id": 333111, "title": "预置检索片"}],
            ) is not None
            seed_ck = identify_cache.build_identify_cache_key(title="预置识别片", media_type="movie", year=2024, season=None)
            assert identify_cache.save_identify_cache(
                seed_db,
                cache_key=seed_ck,
                media_type="movie",
                title="预置识别片",
                year=2024,
                tmdb_id="333222",
                season=None,
                stage="tmdb",
                confidence=0.95,
            ) is not None

        fake_det = {
            "id": 991122,
            "title": "写锁旁路电影",
            "original_title": "Bypass Lock Movie",
            "release_date": "2024-09-01",
            "poster_path": "/bypass.jpg",
            "status": "Released",
            "vote_average": 8.1,
            "vote_count": 200,
        }
        monkeypatch.setattr(tmdb_cache, "_fetch_tmdb_detail", lambda *_a, **_kw: (fake_det, [], []))

        new_ck = identify_cache.build_identify_cache_key(title="写锁期间新片", media_type="movie", year=2025, season=None)
        t0 = time.monotonic()
        with SessionCls() as caller_db:
            assert sqlite_session_holds_write_lock(caller_db) is False
            pending_row = StrmScrapeItem(
                rel_path="115/电影/持写锁/a.strm",
                dir_rel="115/电影/持写锁",
                file_name="a.strm",
                media_type="movie",
                title="已 flush 持写锁业务行",
                status="pending",
                locked=False,
            )
            caller_db.add(pending_row)
            caller_db.flush()
            flushed_id = int(pending_row.id)
            assert sqlite_session_holds_write_lock(caller_db) is True

            # 1) get_tmdb_detail_cached 零自锁，返回真实 details 且状态为 ok
            configured, details, _uw, _ew, row = tmdb_cache.get_tmdb_detail_cached(
                caller_db,
                media_type="movie",
                tmdb_id=991122,
            )
            assert configured is True
            assert isinstance(details, dict) and details["id"] == 991122
            st, err_msg, _exc = tmdb_cache.classify_tmdb_detail_result(configured, details, row)
            assert st == "ok", f"预期 ok，实际={st} err={err_msg}"

            # 2) put_cached_search 0ms 跳过第二连接写缓存
            put_res = tmdb_search_cache.put_cached_search(
                caller_db,
                language="zh-CN",
                media_type="movie",
                query="写锁期间新片",
                year="2025",
                results=[{"id": 991122, "title": "写锁期间新片"}],
            )
            assert put_res is None

            # 3) save_identify_cache 0ms 跳过且不污染内存缓存
            save_res = identify_cache.save_identify_cache(
                caller_db,
                cache_key=new_ck,
                media_type="movie",
                title="写锁期间新片",
                year=2025,
                tmdb_id="991122",
                season=None,
                stage="tmdb",
                confidence=0.92,
            )
            assert save_res is None
            assert identify_cache._mem_get(new_ck) is None

            # 4) WAL 只读缓存查询照常命中且不因 hits 写回阻塞
            cached_search = tmdb_search_cache.get_cached_search(
                caller_db,
                language="zh-CN",
                media_type="movie",
                query="预置检索片",
                year="2024",
            )
            assert cached_search is not None and cached_search[0]["id"] == 333111
            cached_id_hit = identify_cache.lookup_identify_cache(caller_db, cache_key=seed_ck)
            assert cached_id_hit is not None and cached_id_hit.tmdb_id == "333222"

            # 调用方事务完好并正常落盘
            assert caller_db.is_active is True
            caller_db.commit()

        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"检测到疑似同线程 SQLite 自死锁，耗时 {elapsed:.2f}s（timeout=5.0s）"

        with SessionCls() as verify_db:
            saved_item = verify_db.get(StrmScrapeItem, flushed_id)
            assert saved_item is not None and saved_item.title == "已 flush 持写锁业务行"
    finally:
        identify_cache.clear_memory_cache()
        outbound_probe_coordinator.reset_all()
        engine.dispose()
