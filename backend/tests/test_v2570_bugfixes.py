"""v2.57.0 后端实机 Bug 回归测试：
1. telegram_user_monitor.probe_user_monitor_connectivity 缺少 global _TG_SEARCH_FLOOD_UNTIL 引发 UnboundLocalError；
2. share_preview_batch._should_persist_invalid_share_link 拦截 SQLAlchemy DetachedInstanceError / 内部运行异常防污染 invalid_share_links；
3. strm_scrape.refresh_index / list_dirs 自动排除 .trash 与隐藏/备份目录。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
import app.models  # noqa: F401
from app.models.strm_scrape import StrmScrapeItem
from app.services import share_preview_batch, telegram_user_monitor
from app.services.dl302_settings import get_or_create_dl302_setting, parse_dl302_config_kv, serialize_dl302_config_kv
from app.services.strm_scrape import scraper as strm_scraper


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


def test_probe_tg_user_no_unbound_local_error(monkeypatch):
    SessionCls = _make_memory_session()
    telegram_user_monitor.reset_user_search_rate_state()

    monkeypatch.setattr(
        telegram_user_monitor.telegram_user_monitor_manager,
        "get_status",
        lambda db: {"telethon_available": True, "connected": False, "monitored_count": 2},
    )
    monkeypatch.setattr(
        telegram_user_monitor,
        "_load_raw_user_monitor_config",
        lambda db: {
            "api_id": "12345",
            "api_hash": "hash",
            "session_string": "sess",
            "monitored_chats": [{"id": 1, "enabled": True}],
        },
    )
    monkeypatch.setattr(
        telegram_user_monitor.telegram_user_monitor_manager,
        "execute_with_session",
        lambda db, cfg, fn, timeout=10.0: (False, {"username": "tester", "id": "42"}),
    )

    with SessionCls() as db:
        res = telegram_user_monitor.probe_user_monitor_connectivity(db, scope="monitored", force=True)
    assert res["ok"] is True, res
    assert res["mode"] == "short_connect_ok"

    # FloodWait 分支更新全局 _TG_SEARCH_FLOOD_UNTIL 也不应报 UnboundLocalError
    class _FakeFlood(Exception):
        seconds = 30

    monkeypatch.setattr(
        telegram_user_monitor.telegram_user_monitor_manager,
        "execute_with_session",
        lambda db, cfg, fn, timeout=10.0: (_ for _ in ()).throw(_FakeFlood("flood")),
    )
    with SessionCls() as db:
        res_flood = telegram_user_monitor.probe_user_monitor_connectivity(db, scope="monitored", force=True)
    assert res_flood["ok"] is False
    assert res_flood["mode"] == "flood_wait"
    telegram_user_monitor.reset_user_search_rate_state()


def test_share_preview_rejects_internal_errors_from_invalid_cache():
    assert share_preview_batch._should_persist_invalid_share_link(
        "DetachedInstanceError: Instance <DriveAccount at 0x7ffa399d7cb0> is not bound to a Session"
    ) is False
    assert share_preview_batch._should_persist_invalid_share_link("UnboundLocalError: local var") is False
    assert share_preview_batch._should_persist_invalid_share_link("搜索总预算超限（>45s）") is False
    assert share_preview_batch._should_persist_invalid_share_link("候选预览超时（>5s）") is False
    # 真实失效分享链接仍正常入库
    assert share_preview_batch._should_persist_invalid_share_link("分享链接已失效或不存在") is True


def test_strm_scrape_excludes_trash_and_backup_dirs(tmp_path: Path):
    strm_root = tmp_path / "strm"
    (strm_root / "电影" / "好片 (2025)").mkdir(parents=True)
    (strm_root / "电影" / "好片 (2025)" / "好片.strm").write_text("http://127.0.0.1/dl2/115/a.mkv\n", encoding="utf-8")
    (strm_root / ".trash" / "旧片").mkdir(parents=True)
    (strm_root / ".trash" / "旧片" / "旧片.strm").write_text("http://127.0.0.1/dl2/115/old.mkv\n", encoding="utf-8")
    (strm_root / "_artifacts-backup-20261130" / "bak").mkdir(parents=True)
    (strm_root / "_artifacts-backup-20261130" / "bak" / "bak.strm").write_text("http://127.0.0.1/dl2/115/b.mkv\n", encoding="utf-8")

    SessionCls = _make_memory_session()
    with SessionCls() as db:
        st = get_or_create_dl302_setting(db)
        kv = parse_dl302_config_kv(st.config_kv)
        kv["StrmRootDir"] = str(strm_root)
        st.config_kv = serialize_dl302_config_kv(kv)
        db.commit()

        summary = strm_scraper.refresh_index(db, strm_root=str(strm_root))
        assert summary["total"] == 1, summary

        # 即使数据库已有历史 .trash 残留行，list_dirs 也应过滤掉
        db.add(StrmScrapeItem(rel_path=".trash/legacy.strm", dir_rel=".trash", file_name="legacy.strm", status="pending", has_nfo=False))
        db.commit()
        dirs = strm_scraper.list_dirs(db)
        assert [d["dir"] for d in dirs] == ["电影"], dirs


def test_scheduler_calendar_zero_builtin_conflicts_over_24h():
    from app.services.scheduler_calendar import build_scheduler_calendar

    SessionCls = _make_memory_session()
    with SessionCls() as db:
        cal = build_scheduler_calendar(db, hours=24)
    assert cal["conflict_count"] == 0, cal["conflicts"][:5]
    names = {j["id"]: j["name"] for j in cal["jobs"]}
    assert names.get("edge_nodes_health_check") == "边缘网关节点心跳巡检"
