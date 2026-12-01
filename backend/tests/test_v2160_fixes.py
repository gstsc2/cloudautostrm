"""v2.16.0 定向回归测试：A1(F-093) / A2(R2-81) / A3(R2-84) / B2(F-044) / C1(BUG-008) / C2(BUG-019)。"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.models.system_config import SystemConfig
from app.schemas.task_browse import SharePreviewBatchIn
from app.services import account_selector, drama_share_autoupdate, share_preview_batch, task_heartbeat
from app.services.notifications import sender


def _make_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


# ---------------------------------------------------------------------------
# A1 (F-093): 通知模板渲染失败回退 default_title / default_content
# ---------------------------------------------------------------------------
def test_a1_f093_template_render_error_falls_back_to_default():
    SessionMaker = _make_session()
    with SessionMaker() as db:
        tpl_cfg = json.loads(json.dumps(sender.DEFAULT_NOTIFY_TEMPLATES, ensure_ascii=False))
        tpl_cfg["events"]["organize_failed"]["title"] = "标题含未知变量 {missing_title_var}"
        tpl_cfg["events"]["organize_failed"]["body"] = "正文含未知变量 {missing_body_var}"
        db.add(SystemConfig(config_key=sender.NOTIFY_TEMPLATES_KEY, config_json=json.dumps(tpl_cfg, ensure_ascii=False)))
        db.commit()

        rendered = sender.render_event_message(
            db,
            "organize_failed",
            {"task_name": "夸克整理"},
            default_title="兜底标题",
            default_content="兜底正文",
        )
        assert rendered == ("兜底标题", "兜底正文")
        assert "{" not in rendered[0] and "{" not in rendered[1]


# ---------------------------------------------------------------------------
# A2 (R2-81): 自动搜源按真实已采集条数上报 + task_heartbeat 结构化 done/total
# ---------------------------------------------------------------------------
def test_a2_r281_auto_search_progress_and_structured_heartbeat():
    SessionMaker = _make_session()
    task_heartbeat.clear_all_heartbeats()
    events: list[tuple[str, str | None, int | None, int | None]] = []

    def _fake_fetch(_db, *, keyword: str, deep: int = 0, drive_type=None):
        return (
            [
                {"shareurl": "https://115cdn.com/s/sw111111", "taskname": f"{keyword} S01E01"},
                {"shareurl": "https://115cdn.com/s/sw222222", "taskname": f"{keyword} S01E02"},
                {"shareurl": "https://115cdn.com/s/sw333333", "taskname": f"{keyword} S01E03"},
            ],
            False,
            None,
        )

    with SessionMaker() as db, patch.object(drama_share_autoupdate, "fetch_task_suggestions", side_effect=_fake_fetch):
        with task_heartbeat.start_task(
            "auto_search_test_1",
            kind="drama_auto_search",
            module="drama_auto_search",
            name="测试搜源",
        ) as hb:
            def _cb(stage, progress=None, done=None, total=None):
                events.append((stage, progress, done, total))
                hb.beat(stage, progress=progress, done=done, total=total)

            filtered, _changed, stats = drama_share_autoupdate._search_candidates(
                db,
                names=["三体", "Three Body"],
                allowed_drives={"115"},
                on_progress=_cb,
            )
            snap = task_heartbeat.snapshot_active_tasks()
            assert snap["active_count"] == 1
            t = snap["tasks"][0]
            assert t["progress_done"] is not None
            assert t["progress_total"] is not None
            assert t["progress_detail"] is not None
            assert stats["fetched_total"] == 6
            assert len(filtered) >= 1

    # 检索返回后必须汇报真实采集数（本词 3 条 / 累计 3 条 & 6 条）
    real_msgs = [p for _s, p, d, tot in events if p and "已采集 3 条（本词 3 条）" in p and d == 1 and tot == 2]
    assert real_msgs, f"未见结构化真实采集进度: {events}"


# ---------------------------------------------------------------------------
# A3 (R2-84): 候选预览并发 max_workers=6 + 单候选超时 + 总预算 + TTL 缓存
# ---------------------------------------------------------------------------
def test_a3_r284_preview_parallel_timeout_budget_and_cache(monkeypatch):
    monkeypatch.setenv("XXM_TESTING", "1")
    SessionMaker = _make_session()
    share_preview_batch.cache_clear()

    class _FakeAdapter:
        DRIVE_TYPE = "quark"
        is_active = True
        no_login = True

        def __init__(self):
            self.calls = 0
            self.fast_started = 0
            self.fast_ready = threading.Event()
            self.lock = threading.Lock()

        def extract_url(self, url: str):
            code = url.rsplit("/", 1)[-1]
            # 避免单账号 acc_lock 竞态导致 slow1 抢在 fast4 之前持锁阻塞
            if "slow" in code:
                self.fast_ready.wait(timeout=0.6)
            return code, "", "", None

        def get_stoken(self, pwd_id: str, _passcode: str):
            with self.lock:
                self.calls += 1
            if "slow" in pwd_id:
                time.sleep(2.5)
            else:
                time.sleep(0.02)
            return {"data": {"stoken": f"st_{pwd_id}"}}

        def get_detail(self, pwd_id: str, _stoken: str, _fid: str):
            if "slow" not in pwd_id:
                with self.lock:
                    self.fast_started += 1
                    if self.fast_started >= 4:
                        self.fast_ready.set()
            return {
                "data": {
                    "list": [
                        {
                            "fid": f"f_{pwd_id}",
                            "file_name": f"Show.S01E05.{pwd_id}.mkv",
                            "size": 1024 * 1024,
                            "updated_at": 1700000000,
                            "dir": False,
                        }
                    ]
                }
            }

    fake_adapter = _FakeAdapter()

    class _FakeMgr:
        def __init__(self, _db, no_login=True):
            self.manager = SimpleNamespace(get_adapter=lambda _name: fake_adapter)

    urls = [
        "https://pan.quark.cn/s/fast1",
        "https://pan.quark.cn/s/fast2",
        "https://pan.quark.cn/s/fast3",
        "https://pan.quark.cn/s/fast4",
        "https://pan.quark.cn/s/slow1",
    ]

    with SessionMaker() as db:
        db.add(
            DriveAccount(
                name="quark-main",
                drive_type="quark",
                cookie="k=v",
                enabled=True,
                is_default=True,
                priority=10,
                runtime_status="active",
            )
        )
        db.commit()

        with (
            patch.object(share_preview_batch, "DatabaseAccountManager", _FakeMgr),
            patch.object(share_preview_batch, "purge_old_preview_batch_cache", return_value=0),
            patch.object(share_preview_batch, "get_cached_preview_batch_item", return_value=(None, False)),
            patch.object(share_preview_batch, "upsert_preview_batch_cache", return_value=False),
            patch.object(share_preview_batch, "upsert_invalid_share_link", return_value=False),
        ):
            t0 = time.monotonic()
            out, _chg = share_preview_batch.preview_share_batch(
                db,
                SharePreviewBatchIn(shareurls=urls, account_name=None),
                max_workers=6,
                per_item_timeout_s=1.2,
                total_budget_s=3.5,
            )
            elapsed = time.monotonic() - t0
            assert elapsed < 2.4, f"慢候选未按时超时截断 elapsed={elapsed:.2f}s"
            by_url = {item.shareurl: item for item in out.items}
            assert [item.shareurl for item in out.items] == urls  # 保序
            assert all(by_url[u].ok for u in urls[:4]), [(u, by_url[u].ok, by_url[u].message) for u in urls]
            assert by_url[urls[4]].ok is False
            assert "超时" in (by_url[urls[4]].message or "")

            # TTL 缓存命中：再次查询 fast1~fast4 不再发网盘请求
            calls_before = fake_adapter.calls
            out2, _chg2 = share_preview_batch.preview_share_batch(
                db,
                SharePreviewBatchIn(shareurls=urls[:4], account_name=None),
                max_workers=6,
            )
            assert len(out2.items) == 4
            assert fake_adapter.calls == calls_before


# ---------------------------------------------------------------------------
# B2 (F-044): 多账号负载均衡 + 指定号失效回落 + 401 冷却 + 单账号兼容
# ---------------------------------------------------------------------------
def test_b2_f044_multi_account_balancing_fallback_cooldown_and_single_compat():
    SessionMaker = _make_session()
    account_selector.reset_runtime_state()

    with SessionMaker() as db:
        db.add_all(
            [
                DriveAccount(
                    name="quark-a",
                    drive_type="quark",
                    cookie="a=1",
                    enabled=True,
                    is_default=True,
                    priority=100,
                    runtime_status="active",
                    profile_json=json.dumps({"used_space": 200, "total_space": 1000}),
                ),
                DriveAccount(
                    name="quark-b",
                    drive_type="quark",
                    cookie="b=1",
                    enabled=True,
                    is_default=False,
                    priority=100,
                    runtime_status="active",
                    profile_json=json.dumps({"used_space": 300, "total_space": 1000}),
                ),
            ]
        )
        db.commit()

        # 1) 同类型两个 active 号：并发 4 个任务按 inflight 均衡分摊（各 >= 1，精确 2 + 2）
        picked: list[str] = []
        contexts = []
        for idx in range(4):
            sel = account_selector.select_for_task(
                db,
                {"shareurl": f"https://pan.quark.cn/s/t{idx}", "taskname": f"并发测试{idx}"},
            )
            assert sel is not None
            picked.append(sel["name"])
            cm = account_selector.acquire_inflight(sel["name"])
            cm.__enter__()
            contexts.append(cm)
        assert picked.count("quark-a") == 2
        assert picked.count("quark-b") == 2
        assert account_selector.get_account_runtime_state("quark-a")["inflight"] == 2
        assert account_selector.get_account_runtime_state("quark-b")["inflight"] == 2
        for cm in contexts:
            cm.__exit__(None, None, None)
        assert account_selector.get_account_runtime_state("quark-a")["inflight"] == 0

        # 2) 指定号 inactive -> 自动回落同类型健康号 + 落盘 operation_logs(module="account_select", action="fallback")
        acc_a = db.execute(select(DriveAccount).where(DriveAccount.name == "quark-a")).scalars().first()
        acc_a.runtime_status = "inactive"
        db.commit()

        sel_fb = account_selector.select_for_task(
            db,
            {"account_name": "quark-a", "shareurl": "https://pan.quark.cn/s/fb1", "taskname": "回落测试"},
        )
        db.commit()
        assert sel_fb is not None
        assert sel_fb["name"] == "quark-b"
        assert sel_fb.get("fallback_from") == "quark-a"
        fb_logs = db.scalars(
            select(OperationLog).where(
                OperationLog.module == "account_select",
                OperationLog.action == "fallback",
            )
        ).all()
        assert len(fb_logs) >= 1

        # 3) 401 冷却：首次冷却 5 分钟（300s），连续 3 次冷却 30 分钟（1800s），冷却期间自动跳过
        acc_a.runtime_status = "active"
        db.commit()
        assert account_selector.is_account_level_error(RuntimeError("HTTP 401 Unauthorized")) == "auth"
        st1 = account_selector.record_outcome("quark-a", ok=False, error_kind="auth")
        assert st1["in_cooldown"] is True
        assert 250.0 <= st1["cooldown_remaining_s"] <= 305.0
        sel_after_cd = account_selector.select_for_task(
            db,
            {"shareurl": "https://pan.quark.cn/s/cd1"},
        )
        assert sel_after_cd is not None and sel_after_cd["name"] == "quark-b"

        account_selector.record_outcome("quark-a", ok=False, error_kind="auth")
        st3 = account_selector.record_outcome("quark-a", ok=False, error_kind="auth")
        assert st3["consecutive_failures"] == 3
        assert 1750.0 <= st3["cooldown_remaining_s"] <= 1805.0

        # 成功后清零冷却
        st_ok = account_selector.record_outcome("quark-a", ok=True)
        assert st_ok["in_cooldown"] is False
        assert st_ok["consecutive_failures"] == 0

        # 4) overview 返回 inflight / cooldown_until / free_ratio
        from app.api.routes.overview import _build_overview_payload

        account_selector.record_outcome("quark-b", ok=False, error_kind="rate_limit")
        payload = _build_overview_payload(db)
        items_by_name = {x["name"]: x for x in payload["accounts"]["items"]}
        assert "inflight" in items_by_name["quark-b"]
        assert items_by_name["quark-b"]["cooldown_until"] is not None
        assert items_by_name["quark-b"]["free_ratio"] == 0.7

    # 5) 单账号兼容：行为与旧版一致
    account_selector.reset_runtime_state()
    with SessionMaker() as db2:
        db2.add(
            DriveAccount(
                name="only-115",
                drive_type="115",
                cookie="c=1",
                enabled=True,
                is_default=True,
                priority=100,
                runtime_status="active",
            )
        )
        db2.commit()
        sel_single = account_selector.select_for_task(db2, {"shareurl": "https://115cdn.com/s/sw999999"})
        assert sel_single is not None and sel_single["name"] == "only-115"


# ---------------------------------------------------------------------------
# C1 (BUG-008): 静默 except 增量基线门禁（当前仓 exit 0，新增 silent except exit 1）
# ---------------------------------------------------------------------------
def test_c1_bug008_swallow_baseline_gate():
    backend_dir = pathlib.Path(__file__).resolve().parent.parent
    script = backend_dir / "scripts" / "check_swallow.py"
    baseline = backend_dir / "scripts" / "swallow_baseline.json"
    assert baseline.exists(), "swallow_baseline.json 缺失"

    proc_ok = subprocess.run(
        [sys.executable, str(script), "--baseline", str(baseline)],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, f"基线检查应通过: {proc_ok.stdout}\n{proc_ok.stderr}"

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        sample_py = tmp_path / "demo.py"
        sample_py.write_text("def f():\n    return 1\n", encoding="utf-8")
        tmp_base = tmp_path / "base.json"
        subprocess.run(
            [sys.executable, str(script), str(tmp_path), "--update-baseline", str(tmp_base)],
            check=True,
            capture_output=True,
            text=True,
        )
        # 故意写入一条新 silent except: pass
        sample_py.write_text(
            "def f():\n    try:\n        return 1\n    except Exception:\n        pass\n",
            encoding="utf-8",
        )
        proc_fail = subprocess.run(
            [sys.executable, str(script), str(tmp_path), "--baseline", str(tmp_base)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_fail.returncode == 1
        assert "demo.py:4" in (proc_fail.stderr + proc_fail.stdout)


# ---------------------------------------------------------------------------
# C2 (BUG-019): ReDoS 灾难回溯正则 `(a+)+$` 全部被拦截且不崩溃
# ---------------------------------------------------------------------------
def test_c2_bug019_redos_regex_rejected_safely():
    import pytest
    from app.core.errors import ApiError
    from app.core.net_safety import safe_compile_regex
    from app.extensions.runtime.magic_rename import MagicRename
    from app.services.extended_subscriptions import _validate_safe_regex

    evil = "(a+)+$"
    with pytest.raises(ValueError):
        safe_compile_regex(evil, max_length=2048)

    with pytest.raises(ApiError):
        _validate_safe_regex(evil)

    mr = MagicRename()
    assert mr._get_compiled(evil) is None
    # 含危险正则时 sub 跳过该规则而不抛出异常
    assert mr.sub(evil, "replaced", "a" * 30 + "!") == "a" * 30 + "!"
