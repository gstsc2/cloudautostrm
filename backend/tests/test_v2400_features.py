"""v2.40.0 核心新能力定向回归测试：
1. 四层双向同步钩子 + Emby Webhook 双模式/缺失 .strm 仍清缓存 + 漂移自愈；
2. 移动 139 分享提取码与裸查询 ?link_id&pwd= 解析；
3. 多账号优先级队列（account_selector）+ 追剧 AI 识别兜底 3 次熔断；
4. 扩展中心 AST 权限审计、精选目录与 AI 一句话生成插件（含 1 轮自修复）；
5. 跨盘同步防和谐假后缀 (.iso)、强制洗码流 (+32B) 与仅重试失败路径匹配。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
from app.extensions.runtime.guessit_fallback import resolve_drama_ai_fallback_target
from app.extensions.runtime.sync_executor_dl302 import (
    _apply_fake_ext,
    _match_only_paths,
    _wrap_wash_stream,
)
from app.models.drive_account import DriveAccount
from app.models.monitor_file_record import MonitorFileRecord
from app.models.strm_scrape import StrmScrapeItem
from app.services import account_selector, emby_webhook, plugin_hub


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def test_cloud139_extract_url_passcode_and_bare_query():
    adapter = Cloud139Adapter()

    # 1. 裸查询 ?link_id 后拼接 &pwd=
    link_id, pwd, *_ = adapter.extract_url("https://caiyun.139.com/m/i?125CdXAbCdEf&pwd=8899")
    assert link_id == "125CdXAbCdEf"
    assert pwd == "8899"

    # 2. shareweb hash 前拼接 ?pwd=
    link_id2, pwd2, *_ = adapter.extract_url("https://yun.139.com/shareweb/?pwd=ab12#/w/i/2i5899TestKey")
    assert link_id2 == "2i5899TestKey"
    assert pwd2 == "ab12"

    # 3. 带空格提取码 + 年份不被误抓
    link_id3, pwd3, *_ = adapter.extract_url("测试剧 (2026) https://yun.139.com/shareweb/#/w/i/2i5899TestKey 提取码 c9d0")
    assert link_id3 == "2i5899TestKey"
    assert pwd3 == "c9d0"


def test_account_selector_honors_preferred_accounts_order(db_session):
    a1 = DriveAccount(name="夸克主号", drive_type="quark", cookie="", enabled=True, is_default=True, priority=10)
    a2 = DriveAccount(name="夸克小号", drive_type="quark", cookie="", enabled=True, is_default=False, priority=50)
    a3 = DriveAccount(name="移动139", drive_type="cloud139", cookie="", enabled=True, is_default=False, priority=5)
    db_session.add_all([a1, a2, a3])
    db_session.commit()

    # 任务指定优先队列 [夸克小号, 夸克主号]，应优先选到 夸克小号
    task_obj = SimpleNamespace(
        account_name=None,
        shareurl="https://pan.quark.cn/s/abcdef123456",
        extra_json='{"preferred_accounts": ["夸克小号", "夸克主号"]}',
    )
    dec = account_selector.select_for_task(db_session, task_obj)
    assert dec is not None
    assert dec["name"] == "夸克小号"

    # 跨网盘优先队列 [移动139, 夸克主号]，当当前分享链为夸克时应匹配同网盘的 夸克主号
    task_obj2 = SimpleNamespace(
        account_name="移动139",
        shareurl="https://pan.quark.cn/s/abcdef123456",
        extra_json='{"preferred_accounts": ["移动139", "夸克主号"]}',
    )
    dec2 = account_selector.select_for_task(db_session, task_obj2)
    assert dec2 is not None
    assert dec2["name"] == "夸克主号"


def test_drama_ai_fallback_circuit_breaker():
    circuit = {"failures": 0}
    fake_cfg = SimpleNamespace(enabled=True, api_key="sk-test", base_url="https://api.example.com/v1", model="gpt-4o-mini")
    with (
        patch("app.services.monitor_organize.ai_provider.load_ai_config", return_value=fake_cfg),
        patch(
            "app.services.monitor_organize.ai_provider.identify_with_ai",
            side_effect=RuntimeError("mock ai gateway down"),
        ) as mock_ai,
    ):
        for _ in range(5):
            res = resolve_drama_ai_fallback_target(
                "25一老猎.mkv",
                tmdb_title="老猎",
                circuit_state=circuit,
            )
            assert res is None
        # 连续 3 次失败后熔断，后 2 次不再调用 AI 网关
        assert mock_ai.call_count == 3
        assert circuit["failures"] == 3


def test_emby_webhook_clean_cache_only_even_when_strm_missing(db_session, tmp_path: Path):
    emby_webhook.update_emby_webhook_config(
        db_session,
        {
            "enabled": True,
            "token": "test-secret-123",
            "dry_run": False,
            "mode": "clean_cache_only",
            "strm_root_override": str(tmp_path),
            "path_mappings": [{"emby_prefix": "/media", "local_prefix": str(tmp_path)}],
        },
    )
    db_session.commit()

    # 预置 StrmScrapeItem 和 MonitorFileRecord，但物理 .strm 已被外部 Emby 删除
    item = StrmScrapeItem(
        rel_path="后会友期 (2025)/Season 01/后会友期.S01E01.strm",
        file_name="后会友期.S01E01.strm",
        dir_rel="后会友期 (2025)/Season 01",
        media_type="tv",
        title="后会友期",
        status="scraped",
    )
    rec = MonitorFileRecord(
        source_id=1,
        fid="fid_hyq_1",
        name="后会友期.S01E01.mkv",
        rel_path="后会友期 (2025)/Season 01/后会友期.S01E01.mkv",
        parent_rel="后会友期 (2025)/Season 01",
        status="done",
        plan_json='{"target_path": "/媒体库/综艺/后会友期 (2025)/Season 01/后会友期.S01E01.mkv"}',
    )
    db_session.add_all([item, rec])
    db_session.commit()

    payload = {
        "Event": "library.deleted",
        "Item": {
            "Name": "后会友期 S01E01",
            "Path": "/media/后会友期 (2025)/Season 01/后会友期.S01E01.strm",
            "Type": "Episode",
        },
    }
    with patch.object(emby_webhook, "load_effective_strm_config", return_value={"strm_root_dir": str(tmp_path)}):
        res = emby_webhook.handle_emby_event(db_session, payload, token="test-secret-123")
    assert res["ok"] is True
    assert res["mode"] == "clean_cache_only"
    assert res.get("cleaned_scrape", 0) >= 1
    assert res.get("cleaned_records", 0) >= 1
    assert res.get("deleted_count", 0) == 0  # 安全默认模式绝不误删云盘文件


def test_plugin_hub_inspect_curated_and_ai_generate_with_repair(db_session):
    # 1. 官方精选配方全部通过严格 AST 权限审计
    catalog = plugin_hub.fetch_market_catalog(db_session, kind="cas")
    assert len(catalog["items"]) >= 2
    assert all(it["has_inline_code"] for it in catalog["items"])

    # 2. 危险代码应被 AST 拦截
    bad_code = "import subprocess\nclass BadPlug:\n    def run(self, task, **kw):\n        subprocess.run(['ls'])\n        return task\n"
    report = plugin_hub.inspect_plugin_source("bad_plug.py", bad_code, kind="cas")
    assert report["ok"] is False
    assert any("subprocess" in v for v in report["violations"])

    # 3. AI 一句话生成插件：首轮返回缺类代码 -> 自动携带报错自修复 1 轮并通过沙箱干跑
    good_code = '''"""AI 生成测试插件"""
import logging
logger = logging.getLogger(__name__)

class DemoNotify:
    plugin_name = "demo_notify"
    plugin_version = "1.0.0"
    default_config = {"webhook_url": ""}  # 回调地址
    default_task_config = {"enable": True}
    is_active = False
    def __init__(self, **kwargs):
        self.webhook_url = str(kwargs.get("webhook_url") or "")
        self.is_active = bool(self.webhook_url)
    def run(self, task, **kwargs):
        return task
'''
    fake_cfg = SimpleNamespace(base_url="https://api.example.com/v1", api_key="sk-test", model="gpt-4o-mini", timeout=30.0)
    responses = [
        ({"choices": [{"message": {"content": "```python\nimport subprocess\n```"}}]}, "", {}),
        ({"choices": [{"message": {"content": f"```python\n{good_code}\n```"}}]}, "", {}),
    ]
    with (
        patch.object(plugin_hub, "load_ai_config", return_value=fake_cfg),
        patch.object(plugin_hub, "post_openai_compatible", side_effect=responses),
    ):
        gen = plugin_hub.generate_plugin_with_ai(db_session, prompt="转存成功后发一个测试通知", kind="cas", plugin_key="demo_notify")
        assert gen["ok"] is True
        assert gen["repaired"] is True
        assert gen["dry_run_ok"] is True
        assert gen["plugin_key"] == "demo_notify"


def test_sync_fake_ext_wash_stream_and_only_paths():
    # 假后缀仅对视频生效，字幕/NFO 不加 .iso
    assert _apply_fake_ext("Movie.2026.mkv", ".iso") == "Movie.2026.mkv.iso"
    assert _apply_fake_ext("Movie.2026.mkv.iso", ".iso") == "Movie.2026.mkv.iso"
    assert _apply_fake_ext("Movie.2026.nfo", ".iso") == "Movie.2026.nfo"
    assert _apply_fake_ext("Movie.2026.ass", ".iso") == "Movie.2026.ass"

    # 强制洗码流尾部准确追加 32B 填充
    pad = b"\x00" * 16 + b"A" * 16
    out = b"".join(_wrap_wash_stream([b"hello", b"world"], pad))
    assert out == b"helloworld" + pad
    assert len(out) == 10 + 32

    # 仅重试失败路径匹配（兼容相对路径与目标全路径）
    assert _match_only_paths("S01/E01.mkv", "/影视/S01/E01.mkv", ("S01/E01.mkv",)) is True
    assert _match_only_paths("S01/E02.mkv", "/影视/S01/E02.mkv", ("S01/E01.mkv",)) is False
    assert _match_only_paths("S01/E01.mkv", "/影视/S01/E01.mkv", ("/影视/S01/E01.mkv",)) is True
