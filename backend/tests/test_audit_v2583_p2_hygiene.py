"""v2.58.3 Batch P2 卫生收口回归测试（F-m01 / F-m02 / F-m09 / post_scrape_one notify_emby）。"""

from __future__ import annotations

import ast
import json
from pathlib import Path

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.strm_scrape import StrmScrapeItem
from app.schemas import strm_scrape as strm_scrape_schema
from app.services import organize_records
from app.services.strm_scrape import ai_assist


def test_p2_f_m01_schemas_strm_scrape_no_service_import_and_all_complete():
    schema_path = Path(strm_scrape_schema.__file__).resolve()
    tree = ast.parse(schema_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("app.services"), f"reverse import detected: {node.module}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("app.services"), f"reverse import detected: {alias.name}"

    expected = {
        "StrmScrapeAiPreviewIn",
        "StrmScrapeAiPreviewWorkOut",
        "StrmScrapeAiPreviewOut",
        "StrmScrapeAiApprovalIn",
        "StrmScrapeAiApplyIn",
        "StrmScrapeAiApplyOut",
        "StrmScrapeBatchLockIn",
        "StrmScrapeBatchLockOut",
        "VALID_IDENTIFY_SOURCES",
        "extract_identify_source",
    }
    exported = set(strm_scrape_schema.__all__)
    assert expected.issubset(exported)
    assert ai_assist.extract_identify_source is strm_scrape_schema.extract_identify_source
    assert strm_scrape_schema.extract_identify_source('{"identify_source": "ai_hit"}') == "ai_hit"


def test_p2_f_m02_apply_identify_source_filter_ai_matches_cleanly():
    with SessionLocal() as db:
        rows = [
            StrmScrapeItem(
                rel_path="p2_m02/ai_hit_spaced.strm",
                file_name="ai_hit_spaced.strm",
                dir_rel="p2_m02",
                status="scraped",
                tmdb_id=101,
                metadata_json=json.dumps({"identify_source": "ai_hit", "overview": "x"}),
            ),
            StrmScrapeItem(
                rel_path="p2_m02/ai_miss_compact.strm",
                file_name="ai_miss_compact.strm",
                dir_rel="p2_m02",
                status="doubt",
                metadata_json='{"identify_source":"ai_miss"}',
            ),
            StrmScrapeItem(
                rel_path="p2_m02/tmdb_with_ai_note.strm",
                file_name="tmdb_with_ai_note.strm",
                dir_rel="p2_m02",
                status="scraped",
                tmdb_id=102,
                metadata_json='{"identify_source": "tmdb", "ai_note": "ai_hit"}',
            ),
        ]
        db.add_all(rows)
        db.commit()

        stmt = ai_assist.apply_identify_source_filter(
            select(StrmScrapeItem).where(StrmScrapeItem.dir_rel == "p2_m02"),
            "ai",
        )
        matched = {r.file_name for r in db.scalars(stmt).all()}
        assert matched == {"ai_hit_spaced.strm", "ai_miss_compact.strm"}


def test_p2_f_m09_organize_records_error_does_not_mask_reason_identify_source():
    assert (
        organize_records.derive_identify_source(
            "none",
            "AI 未给出可信结果（置信度 0.35）",
            error="网盘移动失败：权限不足",
        )
        == "ai_miss"
    )
    assert (
        organize_records.derive_identify_source(
            "none",
            "AI 兜底识别命中",
            error="目标文件已存在",
        )
        == "ai_hit"
    )

    with SessionLocal() as db:
        src = MonitorSource(
            name="p2_m09_src",
            source_type="local",
            account_name="",
            dir_path="/inbox",
        )
        db.add(src)
        db.flush()
        task = MonitorOrganizeTask(
            name="p2_m09_task",
            source_id=int(src.id),
            target_root="/media",
        )
        db.add(task)
        db.flush()
        run = MonitorOrganizeRun(
            task_id=int(task.id),
            source_id=int(src.id),
            trigger="manual",
            status="failed",
        )
        db.add(run)
        db.flush()
        plan_item = MonitorOrganizePlanItem(
            run_id=int(run.id),
            fid="fid_p2_m09",
            origin_path="/inbox/mystery.mkv",
            origin_name="mystery.mkv",
            target_dir="/media",
            target_name="mystery.mkv",
            action="move",
            status="failed",
            identify_stage="none",
            reason="AI 未给出可信结果（低置信度）",
            error="网盘移动失败：配额不足",
        )
        db.add(plan_item)
        db.commit()

        recs = organize_records._collect_unified_records(db, limit_per_table=50)
        target = next(r for r in recs if r["fid"] == "fid_p2_m09")
        assert target["identify_source"] == "ai_miss"
        assert target["reason"] == "网盘移动失败：配额不足"


def test_p2_scrape_one_route_forwards_notify_emby_false(monkeypatch):
    from app.api.routes import strm_scrape as strm_scrape_route

    captured: dict[str, object] = {}

    def _fake_scrape_one(db, item_id, **kwargs):
        captured["item_id"] = item_id
        captured.update(kwargs)
        item = StrmScrapeItem(
            id=int(item_id),
            rel_path="p2_one/a.strm",
            file_name="a.strm",
            dir_rel="p2_one",
            status="scraped",
            tmdb_id=550,
            locked=False,
            has_nfo=True,
            has_poster=False,
            metadata_json='{"identify_source": "tmdb"}',
        )
        return item, "scraped"

    monkeypatch.setattr(strm_scrape_route.scraper, "scrape_one", _fake_scrape_one)
    monkeypatch.setattr(strm_scrape_route, "_audit", lambda *a, **k: None)

    class _DummyDB:
        def commit(self):
            pass

        def refresh(self, _obj):
            pass

    class _DummyUser:
        username = "admin"

    out = strm_scrape_route.post_scrape_one(
        item_id=7,
        request=None,  # type: ignore[arg-type]
        download_images=False,
        download_episode_thumbs=False,
        notify_emby=False,
        current=_DummyUser(),  # type: ignore[arg-type]
        db=_DummyDB(),  # type: ignore[arg-type]
    )
    assert out.id == 7
    assert captured["download_images"] is False
    assert captured["notify_emby"] is False
