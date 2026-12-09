"""v2.58.3 增量审计 Batch P1（F-M01 ~ F-M07）隔离库回归测试。

覆盖：
1. F-M01 + F-M02: AI 预览/应用 Schema 对齐（350+ 字符 reason、600 集长剧、year>=1870、bool 过滤、跨 approval 去重）、
   reused=True 返回 deferred_rescrape=True 与事务内统一审计落盘；
2. F-M03: Emby 局部刷新 35 部作品目录不折叠到 /strm/115、>100 目录分批入队不截断、
   纯 NFO 刷新跳过全表 prune_dead_strm_scrape_items、rematch_item(<=30集) 触发局部刷新；
3. F-M04: identify_with_ai NaN 置信度拦截、list reason 不崩、被拒低分候选不污染 result.title/details、
   幻觉 tmdb_id 拦截、_fetch_details_with_aliases(None) 不二次 force_refresh、TV 轻量别名不拉季详情、ai_assist 异常脱敏；
4. F-M06 + F-M07: version.py 严格 URL/handle/repo 校验防欺骗/XSS/500/路径穿越，
   TelegramBotManager 启动瞬断重试成功、改代理不重复刷屏、停止态禁发消息。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core import version as app_version
from app.db.base import Base
import app.models  # noqa: F401
from app.models.audit_log import AuditLog
from app.models.strm_scrape import StrmScrapeItem
from app.models.tmdb_setting import TMDBSetting
from app.models.user import User
from app.schemas.strm_scrape import StrmScrapeAiApprovalIn, StrmScrapeAiApplyOut, StrmScrapeAiPreviewIn
from app.services import tmdb_cache
from app.services.dl302_strm_parts import media_refresh
from app.services.monitor_organize import ai_provider, identify
from app.services.outbound_probe_coordinator import outbound_probe_coordinator
from app.services.post_ingest_pipeline import PostIngestPipeline, PostIngestRequest
from app.services.strm_scrape import ai_assist, scraper
from app.services.telegram_bot import formatters as tg_formatters


def _make_file_db(tmp_path: Path, name: str):
    db_path = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 2.0},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    return engine, SessionCls


# ---------------------------------------------------------------------------
# 1. [F-M01 + F-M02] AI 预览/应用 Schema 契约对齐、去重与 reused=True 反伪绿
# ---------------------------------------------------------------------------


def test_fm01_fm02_ai_apply_schema_dedup_bool_and_reused_deferred(tmp_path: Path, monkeypatch):
    # 1a) Schema 对齐：允许 350+ 字符 reason、600 集长剧、1888 年经典老片；preview item_ids 上限 2000
    long_reason = "说明" * 200  # 400 chars
    big_ids = list(range(1, 601))
    appr = StrmScrapeAiApprovalIn(
        item_ids=big_ids,
        media_type="tv",
        tmdb_id=37854,
        title="海贼王",
        year=1888,
        reason=long_reason,
    )
    assert len(appr.item_ids) == 600
    assert len(appr.reason or "") == 400
    assert appr.year == 1888

    with pytest.raises(ValidationError):
        StrmScrapeAiPreviewIn(item_ids=list(range(1, 2005)))

    engine, SessionCls = _make_file_db(tmp_path, "fm01_02.db")
    try:
        with SessionCls() as db:
            u = User(username="fm01admin", email="fm01@example.com", hashed_password="x", is_active=True)
            i1 = StrmScrapeItem(
                rel_path="115/电视剧/长剧/S01E01.strm",
                dir_rel="115/电视剧/长剧",
                file_name="S01E01.strm",
                media_type="tv",
                title="长剧",
                status="doubt",
                locked=False,
            )
            i2 = StrmScrapeItem(
                rel_path="115/电视剧/长剧/S01E02.strm",
                dir_rel="115/电视剧/长剧",
                file_name="S01E02.strm",
                media_type="tv",
                title="长剧",
                status="doubt",
                locked=False,
            )
            db.add_all([u, i1, i2])
            db.commit()
            uid, id1, id2 = int(u.id), int(i1.id), int(i2.id)

        # 1b) 跨 approval 重复 item_id 去重 + bool 过滤 + submit_scrape_job reused=True -> deferred_rescrape=True
        monkeypatch.setattr(
            scraper,
            "submit_scrape_job",
            lambda **_kw: {"ok": True, "reused": True, "message": "已有任务运行中"},
        )
        with SessionCls() as db:
            res = ai_assist.apply_ai_fallback_approvals(
                db,
                approvals=[
                    {
                        "item_ids": [True, False, id1, id2],
                        "media_type": "tv",
                        "tmdb_id": 50001,
                        "title": "长剧正名",
                        "year": 2024,
                        "reason": long_reason,
                    },
                    {
                        # 与前一项重复 id2：绝不重复计入 applied_items 或覆盖前一项
                        "item_ids": [id2],
                        "media_type": "movie",
                        "tmdb_id": 99999,
                        "title": "重复项不应覆盖",
                    },
                ],
                start_scrape=True,
            )
            assert res["applied_works"] == 1
            assert res["applied_items"] == 2
            assert res["item_ids"] == sorted([id1, id2])
            assert res["deferred_rescrape"] is True
            assert "待完成后请手动补刮" in res["message"]
            out_model = StrmScrapeAiApplyOut(**res)
            assert out_model.deferred_rescrape is True

        with SessionCls() as db:
            r2 = db.get(StrmScrapeItem, id2)
            assert r2 is not None and r2.tmdb_id == 50001 and r2.media_type == "tv"

        # 1c) 路由层 post_ai_apply 将审计写入与索引更新纳入同一事务并在 submit_scrape_job 之前落盘
        from app.api.routes import strm_scrape as strm_scrape_route
        from app.core.deps import CurrentUser
        from app.core.permissions import TASK_RUN, TASK_WRITE
        from app.schemas.strm_scrape import StrmScrapeAiApplyIn

        with SessionCls() as db:
            i3 = StrmScrapeItem(
                rel_path="115/电影/审计同事务/a.strm",
                dir_rel="115/电影/审计同事务",
                file_name="a.strm",
                media_type="movie",
                title="审计同事务",
                status="doubt",
                locked=False,
            )
            db.add(i3)
            db.commit()
            id3 = int(i3.id)

        audit_seen_before_job = {"count": 0}

        def _fake_submit(**_kw):
            with SessionCls() as check_db:
                audit_seen_before_job["count"] = len(
                    list(check_db.scalars(select(AuditLog).where(AuditLog.action == "strm_scrape.ai.apply")).all())
                )
            return {"ok": True, "reused": True}

        monkeypatch.setattr(scraper, "submit_scrape_job", _fake_submit)
        fake_req = SimpleNamespace(headers={"user-agent": "pytest"}, client=SimpleNamespace(host="127.0.0.1"))
        cur_user = CurrentUser(
            user=SimpleNamespace(id=uid, username="fm01admin", is_active=True),
            roles=["admin"],
            permissions={TASK_WRITE, TASK_RUN},
        )
        with SessionCls() as db:
            route_out = strm_scrape_route.post_ai_apply(
                request=fake_req,  # type: ignore[arg-type]
                payload=StrmScrapeAiApplyIn(
                    approvals=[
                        StrmScrapeAiApprovalIn(
                            item_ids=[id3],
                            media_type="movie",
                            tmdb_id=60001,
                            title="审计同事务",
                            reason=long_reason,
                        )
                    ],
                    start_scrape=True,
                ),
                current=cur_user,
                db=db,
            )
            assert route_out.deferred_rescrape is True
            assert audit_seen_before_job["count"] == 1
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. [F-M03] Emby 刷新防折叠账号顶层、>100 分批不截断、rematch 刷新、跳过全表 prune
# ---------------------------------------------------------------------------


def test_fm03_emby_refresh_depth_batching_rematch_and_skip_prune(tmp_path: Path, monkeypatch):
    # 2a) 35 个作品目录（115/Show00..34）不得上卷折叠到账号顶层 /strm/115，应分 2 批（30 + 5）下发
    dirs_35 = [f"115/Show{i:02d}" for i in range(35)]
    collapsed = media_refresh.collapse_dirty_dirs("/strm", dirs_35, max_dirs=30, allow_root=False, min_depth_offset=2)
    assert "/strm/115" not in collapsed
    assert len(collapsed) == 35

    dispatched_batches: list[list[str]] = []
    from app.services.media_post import refresh as media_post_refresh

    def _fake_refresh_enabled(db, *, paths, deleted_paths, **_kw):
        dispatched_batches.append(list(paths))
        return {"ok": True, "total": 1, "success": 1, "failed": 0, "targets": []}

    monkeypatch.setattr(media_post_refresh, "refresh_dirty_dirs_enabled", _fake_refresh_enabled)
    engine, SessionCls = _make_file_db(tmp_path, "fm03.db")
    try:
        with SessionCls() as db:
            res_mr = media_refresh.refresh_media_for_strm_dirty_dirs(
                db,
                root_dir="/strm",
                changed_dirs=dirs_35,
                trigger="strm_scrape_nfo",
                max_dirs=30,
            )
        assert res_mr["ok"] is True
        assert "/strm/115" not in (res_mr.get("paths") or [])
        assert [len(b) for b in dispatched_batches] == [30, 5]

        # 2b) _enqueue_emby_refresh_for_scraped_dirs 对 125 个目录分批入队，绝不截断 [:100]
        from app.services import post_ingest_pipeline as pip_mod

        enqueued_chunks: list[list[str]] = []
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.delenv("XXM_TESTING", raising=False)
        monkeypatch.setattr(
            pip_mod.post_ingest_pipeline,
            "enqueue",
            lambda req: (enqueued_chunks.append(list(req.changed_dirs)) or {"ok": True, "queued": True}),
        )
        dirs_125 = [f"115/剧集/Show{i:03d}" for i in range(125)]
        assert scraper._enqueue_emby_refresh_for_scraped_dirs(Path("/strm"), dirs_125, trigger="strm_scrape_nfo") is True
        assert [len(c) for c in enqueued_chunks] == [100, 25]
        assert sum(len(c) for c in enqueued_chunks) == 125

        # 2c) PostIngestPipeline 在 want_strm=False 且 trigger=strm_scrape_* 时跳过全表 prune_dead_strm_scrape_items
        from app.services import media_sync_hooks

        prune_calls = {"n": 0}
        monkeypatch.setattr(
            media_sync_hooks,
            "prune_dead_strm_scrape_items",
            lambda _db: (prune_calls.__setitem__("n", prune_calls["n"] + 1) or 0),
        )
        pip = PostIngestPipeline()
        with SessionCls() as db:
            pip.run_sync(
                PostIngestRequest(
                    account_id=0,
                    storage_kind="cloud",
                    root_dir="/strm",
                    changed_dirs=["115/剧集/Show01"],
                    trigger="strm_scrape_nfo",
                    want_strm=False,
                    want_sidecar=False,
                    want_nfo=False,
                    want_media_refresh=False,
                    want_cas=False,
                    want_prewarm=False,
                ),
                db=db,
            )
            assert prune_calls["n"] == 0, "纯 NFO 刷新绝不应触发全表 prune_dead_strm_scrape_items"

            pip.run_sync(
                PostIngestRequest(
                    account_id=0,
                    storage_kind="cloud",
                    root_dir="/strm",
                    changed_dirs=["115/剧集/Show01"],
                    trigger="manual_cleanup",
                    want_strm=False,
                    want_sidecar=False,
                    want_nfo=False,
                    want_media_refresh=False,
                    want_cas=False,
                    want_prewarm=False,
                ),
                db=db,
            )
            assert prune_calls["n"] == 1

        # 2d) rematch_item 同步重刮 <=30 集成功后触发局部 Emby 通知
        strm_root = tmp_path / "strm"
        ep_dir = strm_root / "115" / "电视剧" / "重匹配剧" / "Season 01"
        ep_dir.mkdir(parents=True, exist_ok=True)
        (ep_dir / "重匹配剧.S01E01.strm").write_text("http://127.0.0.1/dl2/1", encoding="utf-8")
        (ep_dir / "重匹配剧.S01E02.strm").write_text("http://127.0.0.1/dl2/2", encoding="utf-8")

        with SessionCls() as db:
            it1 = StrmScrapeItem(
                rel_path="115/电视剧/重匹配剧/Season 01/重匹配剧.S01E01.strm",
                dir_rel="115/电视剧/重匹配剧/Season 01",
                file_name="重匹配剧.S01E01.strm",
                media_type="tv",
                title="重匹配剧",
                season=1,
                episode=1,
                status="doubt",
            )
            it2 = StrmScrapeItem(
                rel_path="115/电视剧/重匹配剧/Season 01/重匹配剧.S01E02.strm",
                dir_rel="115/电视剧/重匹配剧/Season 01",
                file_name="重匹配剧.S01E02.strm",
                media_type="tv",
                title="重匹配剧",
                season=1,
                episode=2,
                status="doubt",
            )
            db.add_all([it1, it2])
            db.commit()
            it1_id = int(it1.id)

        rematch_emby_calls: list[tuple[list[str], str]] = []
        monkeypatch.setattr(
            scraper,
            "get_tmdb_detail_cached",
            lambda _db, *, media_type, tmdb_id, **_kw: (
                True,
                {"id": int(tmdb_id), "name": "重匹配剧", "first_air_date": "2024-01-01", "genres": []},
                [],
                [],
                None,
            ),
        )
        monkeypatch.setattr(
            scraper,
            "_enqueue_emby_refresh_for_scraped_dirs",
            lambda _root, dirs, *, trigger="strm_scrape_nfo": (rematch_emby_calls.append((sorted(dirs), trigger)) or True),
        )
        with SessionCls() as db:
            scraper.rematch_item(
                db,
                it1_id,
                media_type="tv",
                tmdb_id=881122,
                title="重匹配剧",
                year=2024,
                rescrape=True,
                download_images=False,
                apply_to_dir=True,
                strm_root=str(strm_root),
            )
        assert rematch_emby_calls == [(["115/电视剧/重匹配剧"], "strm_scrape_rematch")]
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 3. [F-M04] AI 鲁棒性、防幻觉、防低分污染、轻量别名与异常脱敏
# ---------------------------------------------------------------------------


def test_fm04_ai_robustness_hallucination_guard_aliases_and_masking(tmp_path: Path, monkeypatch):
    cfg = ai_provider.AIConfig(
        enabled=True,
        base_url="https://ai.example/v1",
        model="test-model",
        api_key="sk-secret-token-99999",
        min_confidence=0.6,
    )

    # 3a) "NaN" / "inf" 置信度必须被拦下（返回 None）
    for bad_conf in ("NaN", "inf", "-inf", float("nan")):
        monkeypatch.setattr(
            ai_provider,
            "chat_json",
            lambda *_a, _c=bad_conf, **_kw: {"kind": "movie", "title": "测试", "confidence": _c, "reason": "ok"},
        )
        assert ai_provider.identify_with_ai(file_name="a.mkv", config=cfg) is None

    # 3b) 非字符串 reason（如 list / int）不抛 AttributeError
    monkeypatch.setattr(
        ai_provider,
        "chat_json",
        lambda *_a, **_kw: {"kind": "movie", "title": "测试", "confidence": 0.9, "reason": ["理由1", 2]},
    )
    ai_ok = ai_provider.identify_with_ai(file_name="a.mkv", config=cfg)
    assert ai_ok is not None and ai_ok["reason"] == "理由1；2"

    engine, SessionCls = _make_file_db(tmp_path, "fm04.db")
    try:
        with SessionCls() as db:
            # 3c) 被拒低分候选严禁污染 result.title / result.details；非数字 tmdb_id 不抛 ValueError
            monkeypatch.setattr(
                identify,
                "tmdb_search",
                lambda *_a, **_kw: (
                    True,
                    [{"id": 90001, "media_type": "movie", "title": "完全无关电影", "release_date": "1999-01-01"}],
                    1,
                    1,
                    1,
                ),
            )
            monkeypatch.setattr(
                identify,
                "_fetch_details_with_aliases",
                lambda *_a, **_kw: {
                    "id": 90001,
                    "title": "完全无关电影",
                    "release_date": "1999-01-01",
                    "genres": [{"id": 99, "name": "Wrong"}],
                    "alternative_titles": {"titles": [{"title": "还是无关"}]},
                },
            )
            r_low = identify.IdentifyResult(media_type="movie", title="原片名", year=2024)
            identify.apply_ai_result_with_tmdb(
                db,
                r_low,
                ai_result={
                    "media_type": "movie",
                    "tmdb_id": "not-a-number",
                    "title": "我想找的片",
                    "year": 2024,
                    "confidence": 0.85,
                    "reason": "test",
                },
                config=cfg,
                input_candidates=[],
            )
            assert r_low.tmdb_id is None
            assert r_low.title == "我想找的片"  # 未被 90001 的「完全无关电影」污染
            assert not r_low.details

            # 3d) AI 直接编造不在输入候选白名单内的幻觉 tmdb_id 必须被拦截丢弃
            monkeypatch.setattr(identify, "tmdb_search", lambda *_a, **_kw: (True, [], 1, 1, 0))
            r_hal = identify.IdentifyResult(media_type="tv", title="未知剧")
            identify.apply_ai_result_with_tmdb(
                db,
                r_hal,
                ai_result={
                    "media_type": "tv",
                    "tmdb_id": "7777777",  # 不在 input_candidates 白名单内
                    "title": "未知剧",
                    "confidence": 0.9,
                    "reason": "hallucinated",
                },
                config=cfg,
                input_candidates=[{"id": 12345, "media_type": "tv", "title": "其它候选"}],
            )
            assert r_hal.tmdb_id is None

            # 3e) _fetch_details_with_aliases 首次返回 None 时绝不再发 force_refresh=True
            monkeypatch.undo()
            detail_calls: list[bool] = []

            def _fake_get_cached(_db, *, media_type, tmdb_id, force_refresh=False):
                detail_calls.append(bool(force_refresh))
                return True, None, [], [], None

            monkeypatch.setattr(identify, "get_tmdb_detail_cached", _fake_get_cached)
            assert identify._fetch_details_with_aliases(db, media_type="movie", tmdb_id=404404) is None
            assert detail_calls == [False], f"首次 None 后严禁再发 force_refresh=True: {detail_calls}"

        # 3f) fetch_tmdb_detail_lightweight 拉 TV 别名时绝不调用 get_tv_season
        with SessionCls() as db:
            db.add(
                TMDBSetting(
                    id=1,
                    config_json=json.dumps({"api_key": "k-light", "language": "zh-CN", "poster_language": "zh-CN"}),
                )
            )
            db.commit()
        outbound_probe_coordinator.reset_all()
        season_calls = {"n": 0}
        tv_detail_calls = {"n": 0}

        class _FakeLightClient:
            def get_tv_details(self, tid: int):
                tv_detail_calls["n"] += 1
                return {"id": tid, "name": "チェンソーマン", "alternative_titles": {"results": [{"title": "电锯人"}]}}

            def get_tv_season(self, *_a, **_kw):
                season_calls["n"] += 1
                raise AssertionError("轻量别名查询严禁拉取 get_tv_season")

        monkeypatch.setattr(tmdb_cache, "_new_tmdb_client", lambda **_kw: _FakeLightClient())
        with SessionCls() as db:
            light = tmdb_cache.fetch_tmdb_detail_lightweight(db, media_type="tv", tmdb_id=114410)
            assert light is not None and light["id"] == 114410
            assert tv_detail_calls["n"] == 1
            assert season_calls["n"] == 0

        # 3g) ai_assist 预览异常 reason 必须经 mask_secrets 脱敏
        with SessionCls() as db:
            db.add(
                StrmScrapeItem(
                    rel_path="115/电影/脱敏测试/a.strm",
                    dir_rel="115/电影/脱敏测试",
                    file_name="a.strm",
                    media_type="movie",
                    title="脱敏测试",
                    status="doubt",
                    locked=False,
                )
            )
            db.commit()
        monkeypatch.setattr(ai_provider, "load_ai_config", lambda _db=None: cfg)
        monkeypatch.setattr(
            identify,
            "identify_file",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("upstream failed api_key=sk-secret-token-99999&token=abc123")),
        )
        prev_err = ai_assist.preview_ai_fallback(session_factory=SessionCls, max_works=5)
        assert prev_err["total_works"] == 1
        err_reason = prev_err["items"][0]["reason"]
        assert "sk-secret-token-99999" not in err_reason
        assert "abc123" not in err_reason
    finally:
        outbound_probe_coordinator.reset_all()
        engine.dispose()


# ---------------------------------------------------------------------------
# 4. [F-M06] version.py 严格 URL/Handle/GitHub Repo 校验与 HTML 转义
# ---------------------------------------------------------------------------


def test_fm06_version_strict_url_and_github_repo_validation(monkeypatch):
    # 多段路径欺骗 / XSS / 换行 / 非 HTTPS / query / 超长 全部拦截
    bad_tg_urls = [
        "https://t.me/evil_scam/cloudautostrm",
        "https://t.me/cloudautostrm\n<script>alert(1)</script>",
        "https://t.me/cloudautostrm?start=evil",
        "https://t.me/cloudautostrm#frag",
        "http://t.me/cloudautostrm",
        "javascript:alert(1)",
        "https://evil.com/cloudautostrm",
        "https://t.me/" + "a" * 130,
        "@bad!handle",
    ]
    for bad in bad_tg_urls:
        monkeypatch.setenv("APP_TELEGRAM_GROUP_URL", bad)
        assert app_version.get_telegram_group_url() == "", f"应拦截非法 TG 地址: {bad!r}"
        assert app_version.get_telegram_group_handle() == ""

    # 合法公开 handle 与私密邀请链接放行
    monkeypatch.setenv("APP_TELEGRAM_GROUP_URL", "@cloudautostrm")
    assert app_version.get_telegram_group_url() == "https://t.me/cloudautostrm"
    assert app_version.get_telegram_group_handle() == "@cloudautostrm"

    monkeypatch.setenv("APP_TELEGRAM_GROUP_URL", "https://t.me/+AbCdEfGh123456")
    assert app_version.get_telegram_group_url() == "https://t.me/+AbCdEfGh123456"
    assert app_version.get_telegram_group_handle() == "https://t.me/+AbCdEfGh123456"

    monkeypatch.setenv("APP_TELEGRAM_GROUP_URL", "https://t.me/joinchat/AbCdEfGh123456")
    assert app_version.get_telegram_group_url() == "https://t.me/joinchat/AbCdEfGh123456"
    assert app_version.get_telegram_group_handle() == "https://t.me/joinchat/AbCdEfGh123456"

    monkeypatch.setenv("APP_TELEGRAM_GROUP_URL", "none")
    assert app_version.get_telegram_group_url() == ""
    assert tg_formatters.telegram_community_footer() == ""

    # GitHub repo 大写 URL 不 500；路径穿越回退默认仓库
    monkeypatch.setenv("APP_GITHUB_REPO", "HTTPS://GITHUB.COM/myorg/myrepo.git")
    assert app_version.get_github_repo() == "myorg/myrepo"

    for bad_repo in ("../orgs", "owner/..", "owner/repo/extra", "https://evil.com/a/b", "a/b..c"):
        monkeypatch.setenv("APP_GITHUB_REPO", bad_repo)
        assert app_version.get_github_repo() == app_version.APP_GITHUB_REPO, f"应拦截非法 repo: {bad_repo!r}"

    # HTML 模式转义防御
    monkeypatch.setattr(tg_formatters, "get_telegram_group_handle", lambda: "")
    monkeypatch.setattr(tg_formatters, "get_telegram_group_url", lambda: "https://t.me/a&<b>")
    escaped_footer = tg_formatters.telegram_community_footer(html_mode=True)
    assert "<" not in escaped_footer and "&lt;b&gt;" in escaped_footer


# ---------------------------------------------------------------------------
# 5. [F-M07] TelegramBotManager 启动瞬断重试成功、改代理不刷屏与停止态保护
# ---------------------------------------------------------------------------


def test_fm07_telegram_bot_manager_retry_and_no_proxy_spam(monkeypatch):
    from app.extensions.runtime import telegram_bot_manager as mgr_mod

    state = {
        "proxy_host": "127.0.0.1",
        "token": "123456:TEST_TOKEN",
        "user_id": 90001,
        "cmd_calls": 0,
        "cmd_fail_once": True,
        "send_calls": 0,
        "send_fail_once": True,
    }

    def _fake_load_cfg(_db):
        return SimpleNamespace(
            enabled=True,
            token=state["token"],
            user_id=state["user_id"],
            api_host="https://api.telegram.org",
            channel_enabled=False,
            proxy_scheme="http",
            proxy_host=state["proxy_host"],
            proxy_port="7890",
            proxy_auth="",
            fallback_proxy_url="",
            proxy_source="direct",
            proxy_summary=f"http://{state['proxy_host']}:7890",
        )

    class _FakeClient:
        def __init__(self, _cfg) -> None:
            pass

        def set_my_commands(self, _cmds):
            state["cmd_calls"] += 1
            if state["cmd_fail_once"]:
                state["cmd_fail_once"] = False
                raise RuntimeError("transient network error")

        def send_message(self, **_kw):
            state["send_calls"] += 1
            if state["send_fail_once"]:
                state["send_fail_once"] = False
                raise RuntimeError("transient startup send error")
            return {"message_id": 1}

    class _FakeHandler:
        def __init__(self, **_kw) -> None:
            pass

    class _DummySession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(mgr_mod, "SessionLocal", lambda: _DummySession())
    monkeypatch.setattr(mgr_mod, "load_telegram_bot_config", _fake_load_cfg)
    monkeypatch.setattr(mgr_mod, "TelegramBotClient", _FakeClient)
    monkeypatch.setattr(mgr_mod, "TelegramBotHandler", _FakeHandler)

    mgr = mgr_mod.TelegramBotManager()
    mgr._allow_startup_notify_in_tests = True
    monkeypatch.setattr(mgr, "_record_bot_log", lambda **_kw: None)

    # 第 1 次加载：set_my_commands 和 send_message 均瞬断失败，状态未锁死
    mgr._load_runtime()
    assert state["cmd_calls"] == 1
    assert state["send_calls"] == 1
    assert mgr._commands_registered_sig is None
    assert mgr._startup_notified_identity is None
    assert mgr._startup_notify_attempts == 1

    # 模拟退避窗口已过，第 2 次加载自动重试注册菜单与发送启动通知并成功
    mgr._startup_notify_next_at = 0.0
    mgr._load_runtime()
    assert state["cmd_calls"] == 2
    assert state["send_calls"] == 2
    assert mgr._commands_registered_sig is not None
    assert mgr._startup_notified_identity == (state["token"], state["user_id"])

    # 修改代理地址并 reload：应重新注册指令，但绝不重复发送启动通知（防刷屏）
    state["proxy_host"] = "192.168.1.99"
    mgr.reload()
    mgr._load_runtime()
    assert state["cmd_calls"] == 3
    assert state["send_calls"] == 2, "修改代理严禁重发启动通知"

    # 更换 token（或 user_id）且 _stop 已置位时，绝不再发启动消息
    state["token"] = "654321:NEW_TOKEN"
    mgr._stop.set()
    mgr._load_runtime()
    assert state["send_calls"] == 2
