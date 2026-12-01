"""v2.15.3 定向回归测试（覆盖 §20 全部 4 项验收缺陷修复）：
- F-089 (P1): three_way_reconcile 调用真实 AdapterFactory.create_adapter（非不存在的 .create）；
              当 enabled && (account_count==0 或存在 skipped_accounts) 时必须 ok=False 且带 warnings（杜绝假绿）
- F-090 (P2): 库健康无 mediainfo 归入 unknown_subtitle，不污染 no_subtitle；摘要与周报通知文案含三类指标与补齐提示
- F-091 (P2): 电影命名正则允许年份后直接跟扩展名（沙丘2.2024.mkv / 末世行者.2026.mkv / 惊声尖叫7.2026.mkv 合规），
              无年份/无点分隔仍命中 bad_naming；综艺/剧集继续由 _TV_NAMING_RE 判定
- F-092 (P3): 模板 instantiate 遇未知占位符（{name}/{n}）不阻断但返回 warnings；合法占位符 {template} - {idx} 无 warnings
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_source import MonitorSource
from app.services import dl302_strm, item_templates, library_health, three_way_reconcile


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


def test_f089_reconcile_uses_create_adapter_and_blocks_false_green():
    SessionMaker = _make_memory_db()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        fake_cfg = {
            "strm_enabled": True,
            "strm_mode": "auto",
            "strm_root_dir": td,
            "strm_prefix_url": "http://127.0.0.1:5116",
        }
        with SessionMaker() as db, patch.object(dl302_strm, "load_effective_strm_config", return_value=fake_cfg):
            acc_ok = DriveAccount(
                name="夸克正常",
                drive_type="quark",
                enabled=True,
                runtime_status="active",
                cookie="k=good",
                config_json=json.dumps({"cookie": "k=good", "302_path": "/媒体库"}),
            )
            acc_bad = DriveAccount(
                name="夸克坏Cookie",
                drive_type="quark",
                enabled=True,
                runtime_status="active",
                cookie="k=bad",
                config_json=json.dumps({"cookie": "k=bad", "302_path": "/媒体库"}),
            )
            db.add_all([acc_ok, acc_bad])
            db.commit()

            # 1) 验证默认路径真正走 AdapterFactory.create_adapter（而非不存在的 .create），并测试 1 坏 1 好 → ok=False + warnings
            calls: list[tuple[str, str]] = []

            class _MockAdapter:
                def __init__(self, should_fail: bool):
                    self.is_active = False
                    self._fail = should_fail

                def init(self):
                    if self._fail:
                        return False
                    self.is_active = True
                    return True

                def get_fids(self, paths):
                    return [{"file_path": paths[0], "fid": "root"}]

                def ls_dir(self, fid, max_items=0):
                    return {"status": 200, "code": 0, "data": {"list": [{"fid": "f1", "file_name": "a.2026.mkv", "dir": False, "size": 100}]}}

            def _fake_create_adapter(drive_type, cookie="", index=0, *, config=None, account_name="", no_login=False):
                calls.append((drive_type, account_name))
                return _MockAdapter(should_fail=(account_name == "夸克坏Cookie"))

            with patch.object(AdapterFactory, "create_adapter", side_effect=_fake_create_adapter):
                rep_partial = three_way_reconcile.run_three_way_drive_scan_sync(db, limit=100)

            assert len(calls) == 2
            assert rep_partial["drive_scan"]["account_count"] == 1
            assert len(rep_partial["drive_scan"]["skipped_accounts"]) == 1
            assert rep_partial["ok"] is False
            assert rep_partial["warnings"]

            # 2) 全账号均失败 → account_count=0 且 ok=False + warnings 非空
            with patch.object(
                AdapterFactory,
                "create_adapter",
                side_effect=lambda *a, **kw: _MockAdapter(should_fail=True),
            ):
                rep_zero = three_way_reconcile.run_three_way_drive_scan_sync(db, limit=100)
            assert rep_zero["drive_scan"]["account_count"] == 0
            assert rep_zero["ok"] is False
            assert any("未覆盖任何账号" in w for w in rep_zero["warnings"])

            # 3) 全账号均成功 → ok=True 且 warnings=[]
            with patch.object(
                AdapterFactory,
                "create_adapter",
                side_effect=lambda *a, **kw: _MockAdapter(should_fail=False),
            ):
                rep_good = three_way_reconcile.run_three_way_drive_scan_sync(db, limit=100)
            assert rep_good["drive_scan"]["account_count"] == 2
            assert rep_good["drive_scan"]["skipped_accounts"] == []
            assert rep_good["ok"] is True
            assert rep_good["warnings"] == []


def test_f090_and_f091_unknown_subtitle_and_movie_naming():
    SessionMaker = _make_memory_db()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        strm_root = Path(td) / "strm"
        (strm_root / "电影").mkdir(parents=True, exist_ok=True)
        # 仅给惊声尖叫7放无字幕的 mediainfo（确认真无字幕），其余无 mediainfo（应入 unknown_subtitle）
        (strm_root / "电影" / "惊声尖叫7.2026-mediainfo.json").write_text(
            json.dumps({"format": {"bit_rate": "12000000", "duration": "6000"}, "streams": [{"codec_type": "video"}]}),
            encoding="utf-8",
        )

        with SessionMaker() as db, patch.object(
            dl302_strm, "load_effective_strm_config", return_value={"strm_root_dir": str(strm_root)}
        ):
            acc = DriveAccount(name="夸克", drive_type="quark", enabled=True, runtime_status="active", cookie="k=v")
            db.add(acc)
            db.flush()

            files = [
                # F-091 验收 1：标准 *.YYYY.mkv 不应被判命名不规范
                ("/媒体库/电影/沙丘2 (2024)/沙丘2.2024.mkv", "沙丘2.2024.mkv", 10_000_000_000),
                ("/媒体库/电影/末世行者 (2026)/末世行者.2026.mkv", "末世行者.2026.mkv", 10_000_000_000),
                ("/媒体库/电影/惊声尖叫7 (2026)/惊声尖叫7.2026.mkv", "惊声尖叫7.2026.mkv", 10_000_000_000),
                # F-091 验收 2：无年份 / 年份前无点 仍应命中 bad_naming
                ("/媒体库/电影/某电影/某电影.mkv", "某电影.mkv", 10_000_000_000),
                ("/媒体库/电影/某电影2/某电影 2024.mkv", "某电影 2024.mkv", 10_000_000_000),
                # F-091 验收 3：综艺/剧集继续由 _TV_NAMING_RE 判
                ("/媒体库/电视剧/综艺/后会友期/Season 01/后会友期.S01E07.上.沉浸版.mp4", "后会友期.S01E07.上.沉浸版.mp4", 4_000_000_000),
            ]
            for idx, (fp, name, sz) in enumerate(files, start=1):
                db.add(
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="quark",
                        parent_fid=f"p{idx}",
                        fid=f"f{idx}",
                        full_path=fp,
                        name=name,
                        is_dir=False,
                        size=sz,
                    )
                )
            db.commit()

            with patch.dict(os.environ, {"LIBRARY_HEALTH_IGNORE_GLOBS": ""}):
                rep = library_health.scan_library_health(db, root="/媒体库", strm_root_override=str(strm_root))
            counts = rep["counts"]
            # F-091: 仅 某电影.mkv 与 某电影 2024.mkv 不规范（2 条），沙丘2/末世行者/惊声尖叫7/后会友期 全部合规
            assert counts["bad_naming"] == 2
            bad_names = {Path(x["path"]).name for x in rep["samples"]["bad_naming"]}
            assert bad_names == {"某电影.mkv", "某电影 2024.mkv"}

            # F-090: 仅惊声尖叫7有 mediainfo 且无字幕轨 -> no_subtitle=1；其余 5 个缺 mediainfo -> unknown_subtitle=5
            assert counts["no_subtitle"] == 1
            assert counts["unknown_subtitle"] == 5

            # 周报通知文案同时包含三类信息与补齐提示
            _title, body = library_health._build_weekly_notify_text(rep)
            assert "无字幕：1" in body
            assert "字幕未知（缺 mediainfo）：5" in body
            assert "mediainfo 补齐" in body


def test_f092_template_placeholder_warnings():
    SessionMaker = _make_memory_db()
    with SessionMaker() as db:
        src = MonitorSource(
            name="源A",
            source_type="account",
            account_name="夸克",
            dir_path="/转存目录/A",
            recursive=True,
            poll_seconds=0,
            enabled=True,
        )
        db.add(src)
        db.commit()

        tpl = item_templates.create_template(db, name="测试模板", from_source_id=src.id)
        db.commit()

        # 不支持的变量 {name} / {n} -> 返回 warnings 且不阻断
        res_warn = item_templates.instantiate_template(db, tpl.id, count=1, name_pattern="{name}-副本{n}", enable=False)
        assert res_warn["ok"] is True
        assert len(res_warn["created"]) == 1
        assert res_warn["warnings"]
        assert "{name}" in res_warn["warnings"][0] and "{n}" in res_warn["warnings"][0]

        # 合法变量 {template} - {idx} -> 无警告
        res_clean = item_templates.instantiate_template(db, tpl.id, count=1, name_pattern="{template} - {idx}", enable=False)
        assert res_clean["ok"] is True
        assert res_clean["warnings"] == []
        assert res_clean["created"][0]["name"] == "测试模板 - 1"
