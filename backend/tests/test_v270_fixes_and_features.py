"""v2.7.0 回归测试：R2-24 ~ R2-39 缺陷修复 + F-062 / F-063 / F-064 / F-064a/b/c / F-064c-1 新功能。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import String, Text, create_engine, inspect

from app.core.net_safety import humanize_adapter_error, merge_preserved_secrets, scrub_sensitive_text
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import SessionLocal
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.models.user import User
from app.services.extended_subscriptions import parse_rss_or_atom
from app.services.monitor_organize import applier, identify, redundant, runner
from app.services.resource_search_providers import NetSearchProvider


def _admin_headers() -> dict[str, str]:
    from app.core.deps import load_user_roles_permissions
    from app.core.security import hash_password
    from app.models.role import Role
    from app.services.setup import ensure_permissions_and_roles

    with SessionLocal() as db:
        ensure_permissions_and_roles(db)
        user = db.query(User).filter(User.username == "admin").first()
        if user is None:
            user = User(
                username="admin",
                email="admin@pytest.local",
                hashed_password=hash_password("AdminPass123!"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            admin_role = db.query(Role).filter(Role.name == "admin").first()
            if admin_role is not None:
                user.roles.append(admin_role)
            db.commit()
        _roles, perms = load_user_roles_permissions(db, user.id)
        token = create_access_token(subject=str(user.id), permissions=perms)
        return {"Authorization": f"Bearer {token}"}


# ==================== 1. Alembic 单 head + MySQL 8.0 DDL 校验 ====================
def test_v270_alembic_single_head_and_mysql_ddl(tmp_path: Path) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    tmp_db = tmp_path / "empty_v270.db"
    env = dict(os.environ)
    env["DATABASE_URL"] = f"sqlite:///{tmp_db.as_posix()}"
    env["XXM_TESTING"] = "1"

    heads = subprocess.check_output(
        [sys.executable, "-m", "alembic", "heads"],
        cwd=str(backend_dir),
        env=env,
        text=True,
    ).strip()
    assert len([ln for ln in heads.splitlines() if ln.strip()]) == 1

    subprocess.check_call([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env)
    eng = create_engine(f"sqlite:///{tmp_db.as_posix()}")
    insp = inspect(eng)
    tables = set(insp.get_table_names())
    assert {"keyword_subscriptions", "rss_subscriptions", "rss_items", "tmdb_subscriptions"}.issubset(tables)
    eng.dispose()

    subprocess.check_call(
        [sys.executable, "-m", "alembic", "downgrade", "20260831_strm_sync_redundant_settle"],
        cwd=str(backend_dir),
        env=env,
    )
    subprocess.check_call([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env)

    # MySQL 8.0 DDL 合规检查
    for tbl_name in ("keyword_subscriptions", "rss_subscriptions", "rss_items", "tmdb_subscriptions"):
        tbl = Base.metadata.tables[tbl_name]
        indexed_cols = {col.name for idx in tbl.indexes for col in idx.columns}
        for col in tbl.columns:
            if isinstance(col.type, Text):
                assert col.server_default is None, f"{tbl_name}.{col.name} 禁止 Text server_default"
            if col.name in indexed_cols and isinstance(col.type, String):
                assert col.type.length is not None and col.type.length <= 512


# ==================== 2. R2-24 & R2-25 冗余区改名与防假成功清理 ====================
def test_r2_24_and_25_redundant_suffix_and_strict_purge(db_session, fake_adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    src_fid = fake_adapter.add_file("/媒体库/电视剧/夜曲/Season 1/夜曲.S01E01.mkv", size=1024)
    assert src_fid

    # 先放一个同名文件到冗余目标目录，触发 .dup- 后缀
    fake_adapter.add_file("/冗余/2026-11/夜曲.S01E01.mkv", size=100)
    outcome = applier._move_to_redundant(
        fake_adapter,
        fid=src_fid,
        origin_name="夜曲.S01E01.mkv",
        final_name="夜曲.S01E01.mkv",
        rel_dir="",
        redundant_root="/冗余",
        layout="flat",
        dir_cache={},
    )
    assert outcome.status == "redundant"
    # R2-25: .dup-xxxx 必须在扩展名之前
    assert outcome.dest_path.endswith(".mkv"), outcome.dest_path
    assert ".dup-" in outcome.dest_path
    assert not outcome.dest_path.endswith(f".dup-{src_fid[:8]}")
    # R2-24: dest_fid 必须是文件自身 fid，而不是目录 fid
    assert outcome.dest_fid == src_fid

    # 写入台账后，测试源缺失/删文件失败时绝不伪造 purged=True
    log_row = OperationLog(
        module="organize_redundant",
        action="move",
        status="success",
        target_name="夜曲.S01E01.mkv",
        detail_json=(
            f'{{"src_path":"/媒体库/电视剧/夜曲/Season 1/夜曲.S01E01.mkv",'
            f'"dst_path":"{outcome.dest_path}","dst_fid":"{src_fid}","account_name":"test"}}'
        ),
    )
    db_session.add(log_row)
    db_session.flush()

    res_fail = redundant.purge_redundant_items(db_session, keep_days=0, dry_run=False)
    assert res_fail["purged"] == 0
    assert len(res_fail["errors"]) >= 1
    assert '"purged": true' not in (log_row.detail_json or "").lower()


# ==================== 3. R2-27 & R2-28 & R2-29 识别与组级归一 ====================
def test_r2_28_season_dir_with_quality_and_audio_channel_residue() -> None:
    # R2-28: 带画质/音轨后缀的季目录必须继续上爬到作品目录，绝不输出 "5 1"
    title = identify.work_title_from_parent("夜曲 (2026)/第 1 季 - 2160p WEB-DL HDR DV H265 DDP 5.1")
    assert title == "夜曲"
    assert identify._is_residue_title("5 1") is True
    assert identify._is_residue_title("7 1") is True
    assert identify._is_residue_title("1917") is False


def test_r2_29_bilingual_query_expansion() -> None:
    queries = identify._expand_bilingual_queries("夜曲 (Nocturne)", "")
    assert "夜曲" in queries
    assert "Nocturne" in queries


def test_r2_27_group_level_title_normalization() -> None:
    class _Rec:
        def __init__(self, parent_rel: str) -> None:
            self.parent_rel = parent_rel

    prepared = [
        {
            "record": _Rec("夜曲 (2026)/Season 1"),
            "parent_work_title": "夜曲",
            "media_type": "tv",
            "category": "日韩剧",
            "category_dir": "日韩剧",
            "state": {
                "title": "夜曲",
                "year": 2026,
                "tmdb_id": "999999",
                "stage": "tmdb",
                "confidence": 0.96,
                "has_explicit_episode": True,
                "needs_confirm": False,
            },
        },
        {
            "record": _Rec("夜曲 (2026)/Season 1"),
            "parent_work_title": "夜曲",
            "media_type": "tv",
            "category": "未分类",
            "category_dir": "未分类",
            "state": {
                "title": "夜曲 (Nocturne)",
                "year": None,
                "tmdb_id": None,
                "stage": "ai",
                "confidence": 0.72,
                "has_explicit_episode": True,
                "needs_confirm": True,
            },
        },
        {
            "record": _Rec("夜曲 (2026)/Season 1"),
            "parent_work_title": "夜曲",
            "media_type": "tv",
            "category": "未分类",
            "category_dir": "未分类",
            "state": {
                "title": "Nocturne",
                "year": None,
                "tmdb_id": None,
                "stage": "rule",
                "confidence": 0.60,
                "has_explicit_episode": True,
                "needs_confirm": True,
            },
        },
    ]
    logs: list[str] = []
    runner._normalize_prepared_groups(prepared, log=logs)
    assert all(e["state"]["title"] == "夜曲" for e in prepared)
    assert all(e["state"]["tmdb_id"] == "999999" for e in prepared)
    assert all(e["category"] == "日韩剧" for e in prepared)
    assert all(e["state"]["needs_confirm"] is False for e in prepared)


# ==================== 4. R2-30 / R2-33 / R2-34 / R2-35 / F-063 ====================
def test_r2_30_33_34_35_cookie_sanitize_secret_preserve_and_error_humanize() -> None:
    # R2-30 & R2-34: 路径配置项过滤 + 非 ASCII Cookie 值自动编码，无 latin-1 崩溃
    safe_dict, header_str = BaseCloudDriveAdapter.sanitize_cookie_header_pairs(
        {
            "SSON": "abc123",
            "static_lsdir_cache_path": "/媒体库",
            "cas_root_dir": "/cas目录",
            "custom": "中文值",
        }
    )
    assert "SSON" in safe_dict
    assert "static_lsdir_cache_path" not in safe_dict
    assert "cas_root_dir" not in safe_dict
    header_str.encode("latin-1")  # 必须可安全编码为 HTTP Header

    # R2-33: 包含 **** 的脱敏值编辑保存时保留原凭据（参数顺序: incoming, prev）
    merged = merge_preserved_secrets(
        {"cookie": "real****3456", "lsdir_cache_path": "/新"},
        {"cookie": "real_secret_token_123456", "lsdir_cache_path": "/旧"},
    )
    assert merged["cookie"] == "real_secret_token_123456"
    assert merged["lsdir_cache_path"] == "/新"

    # R2-35: 异常人话映射，不泄露内部接口路径
    msg = humanize_adapter_error(RuntimeError("401 Client Error: Unauthorized for url: https://api.example.com/v1/secret/path?token=xyz"))
    assert "401" in msg or "登录" in msg or "过期" in msg
    assert "/v1/secret/path" not in msg

    # F-063: 脱敏工具不泄露明文 SSON/JWT
    scrubbed = scrub_sensitive_text("Cookie: SSON=supersecretvalue12345; token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig12345")
    assert "supersecretvalue12345" not in scrubbed
    assert "eyJhbGciOiJIUzI1NiJ9" not in scrubbed


# ==================== 5. R2-26 网盘浏览边界与禁用拦截 ====================
def test_r2_26_sync_netdisk_browse_rejects_disabled_account() -> None:
    headers = _admin_headers()
    with SessionLocal() as db:
        acc = DriveAccount(
            name="disabled-browse-test",
            drive_type="quark",
            cookie="",
            enabled=False,
            runtime_status="inactive",
            last_error="Cookie 已失效，请重新登录",
        )
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/sync-tasks/netdisk/browse",
            headers=headers,
            json={
                "account_name": "disabled-browse-test",
                "shareurl": "https://pan.quark.cn/s/test123",
                "dir_path": "/媒体库",
            },
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body.get("code") in {"DRIVE_ACCOUNT_INACTIVE", "SYNC_NETDISK_ACCOUNT_INVALID"}
    finally:
        with SessionLocal() as db:
            row = db.get(DriveAccount, acc_id)
            if row:
                db.delete(row)
                db.commit()


# ==================== 6. R2-37 / R2-38 / R2-39 搜索源默认与健康检查 ====================
def test_r2_37_38_39_resource_search_health_and_defaults() -> None:
    assert NetSearchProvider.default_enabled is False
    assert NetSearchProvider.display_name == "内置聚合"

    client = TestClient(app)
    headers = _admin_headers()
    resp = client.get("/api/resource-search/health", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "items" in data and len(data["items"]) >= 3
    names = {it["key"]: it["display_name"] for it in data["items"]}
    assert names.get("net") == "内置聚合"


# ==================== 7. F-062 库内重整 REST 闭环 ====================
def test_f062_library_repair_state_and_runs_routes() -> None:
    client = TestClient(app)
    headers = _admin_headers()
    st = client.get("/api/library-repair/state", headers=headers)
    assert st.status_code == 200
    assert "running" in st.json()

    runs = client.get("/api/library-repair/runs", headers=headers)
    assert runs.status_code == 200
    assert isinstance(runs.json().get("items"), list)


# ==================== 8. F-064a/b/c 扩展订阅 CRUD & XML 解析 ====================
def test_f064_extended_subscriptions_crud_and_rss_atom_parser() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Test</title>
    <item><guid>g1</guid><title>夜曲 S01E01 2160p</title><link>https://example.com/1</link></item>
    </channel></rss>"""
    atom_xml = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"><title>Test Atom</title>
    <entry><id>a1</id><title>沙丘2 2024 4K</title><link rel="alternate" href="https://example.com/2"/></entry>
    </feed>"""
    assert parse_rss_or_atom(rss_xml)[0]["title"] == "夜曲 S01E01 2160p"
    assert parse_rss_or_atom(atom_xml)[0]["title"] == "沙丘2 2024 4K"

    client = TestClient(app)
    headers = _admin_headers()

    # Keyword Sub CRUD
    rk = client.post(
        "/api/subscriptions/keyword",
        headers=headers,
        json={"name": "测试关键词", "keywords": ["夜曲"], "quality": ["4K"]},
    )
    assert rk.status_code == 200
    kid = rk.json()["id"]
    assert any(x["id"] == kid for x in client.get("/api/subscriptions/keyword", headers=headers).json()["items"])
    assert client.delete(f"/api/subscriptions/keyword/{kid}", headers=headers).status_code == 200

    # RSS Sub CRUD
    rr = client.post(
        "/api/subscriptions/rss",
        headers=headers,
        json={"name": "测试RSS", "feed_url": "https://example.com/feed.xml"},
    )
    assert rr.status_code == 200
    rid = rr.json()["id"]
    assert any(x["id"] == rid for x in client.get("/api/subscriptions/rss", headers=headers).json()["items"])
    assert client.delete(f"/api/subscriptions/rss/{rid}", headers=headers).status_code == 200

    # TMDB Sub CRUD
    rt = client.post(
        "/api/subscriptions/tmdb",
        headers=headers,
        json={"name": "测试TMDB榜", "kind": "discover", "media_type": "tv", "min_vote": 8.0},
    )
    assert rt.status_code == 200
    tid = rt.json()["id"]
    assert any(x["id"] == tid for x in client.get("/api/subscriptions/tmdb", headers=headers).json()["items"])
    assert client.delete(f"/api/subscriptions/tmdb/{tid}", headers=headers).status_code == 200


# ==================== 9. F-064c-1 TMDB 发现榜单接口 ====================
def test_f064c1_tmdb_discover_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.routes import media_discovery as md_route

    monkeypatch.setattr(
        md_route,
        "tmdb_discover",
        lambda db, *, media_type, kind, page: (
            True,
            [{"id": 101, "media_type": media_type, "title": "示例电影", "vote_average": 8.6, "release_date": "2026-01-01"}],
            page,
            10,
            200,
        ),
    )
    client = TestClient(app)
    headers = _admin_headers()
    resp = client.get("/api/media/tmdb/discover?type=movie&kind=popular&page=1", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is True
    assert body["total_pages"] == 10
    assert body["items"][0]["id"] == 101
