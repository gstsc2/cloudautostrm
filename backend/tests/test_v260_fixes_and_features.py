"""cloudautostrm v2.6.0 全量回归测试：R2-21 / R2-22 / R2-23 / F-055 / F-057 / F-059 / F-060 / F-061 / F-042 / F-045。"""

from __future__ import annotations

import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from app.core import outbound
from app.core.security import create_access_token
from app.db.session import SessionLocal
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.role import Role
from app.models.user import User
from app.services import dl302_strm, drive_account_lsdir_scan
from app.services.monitor_organize import applier, runner, scanner


def _admin_headers() -> dict[str, str]:
    with SessionLocal() as db:
        admin_role = db.execute(select(Role).where(Role.name == "admin")).scalars().first()
        user = db.execute(select(User).order_by(User.id.asc())).scalars().first()
        if user is None:
            user = User(
                username="v260_admin",
                email="v260_admin@pytest.local",
                hashed_password="x",
                is_active=True,
            )
            db.add(user)
            db.flush()
        if admin_role is not None and admin_role not in user.roles:
            user.roles.append(admin_role)
            db.commit()
        perms = [
            "task:read",
            "task:write",
            "task:run",
            "notify:read",
            "notify:write",
            "user:read",
            "user:write",
            "audit:read",
            "drive_account:read",
            "drive_account:write",
        ]
        token = create_access_token(subject=str(user.id), permissions=perms)
        return {"Authorization": f"Bearer {token}"}


def test_v260_alembic_single_head_and_empty_db_upgrade_downgrade(tmp_path: Path) -> None:
    """校验唯一 head = 20260831_strm_sync_redundant_settle 且空库升降级幂等。"""
    backend_dir = Path(__file__).resolve().parents[1]
    tmp_db = tmp_path / "empty_v260.db"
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
    history = subprocess.check_output(
        [sys.executable, "-m", "alembic", "history"],
        cwd=str(backend_dir),
        env=env,
        text=True,
    )
    assert "20260831_strm_sync_redundant_settle" in history

    subprocess.check_call([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env)
    eng = create_engine(f"sqlite:///{tmp_db.as_posix()}")
    insp = inspect(eng)
    assert "strm_sync_state" in insp.get_table_names()
    assert any(c["name"] == "settle_scans" for c in insp.get_columns("monitor_sources"))
    assert any(c["name"] == "stable_scans" for c in insp.get_columns("monitor_file_records"))
    assert any(c["name"] == "redundant_config" for c in insp.get_columns("monitor_organize_tasks"))
    eng.dispose()

    subprocess.check_call(
        [sys.executable, "-m", "alembic", "downgrade", "20260830_ops_logs_sessions_backup"],
        cwd=str(backend_dir),
        env=env,
    )
    subprocess.check_call([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env)


def test_r2_22_cloud189_qrcode_uses_full_qr_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-22: 天翼云盘扫码 image.do 必须传 getUUID.do 返回的完整 qr_uuid。"""
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter

    captured_params: list[dict] = []

    monkeypatch.setattr(
        Cloud189Adapter,
        "_get_login_url_params",
        lambda self: {"lt": "lt1", "reqId": "req1", "appKey": "cloud"},
    )
    monkeypatch.setattr(
        Cloud189Adapter,
        "_request_json",
        lambda self, *_a, **_kw: {
            "result": 0,
            "uuid": "https://open.e.189.cn/api/account/qrClinentLogin.do?paras=new_uuid%3Dreal123%7Ccloud",
            "encryuuid": "hexenc123",
            "encodeuuid": "enc123",
        },
    )

    def _fake_request(self, _method, _url, **kwargs):
        captured_params.append(dict(kwargs.get("params") or {}))
        return SimpleNamespace(content=b"\x89PNG\r\n\x1a\nfake")

    monkeypatch.setattr(Cloud189Adapter, "_request", _fake_request)
    res = Cloud189Adapter.start_qrcode_auth()
    assert res["success"] is True
    assert len(captured_params) == 1
    assert "qrClinentLogin.do" in captured_params[0]["uuid"]
    assert captured_params[0]["uuid"] != "enc123"


def test_r2_23_pnpm_workspace_has_packages() -> None:
    """R2-23: pnpm-workspace.yaml 必须声明 packages 字段以兼容 pnpm 9 构建。"""
    ws_file = Path(__file__).resolve().parents[2] / "frontend" / "pnpm-workspace.yaml"
    content = ws_file.read_text(encoding="utf-8")
    assert "packages:" in content
    assert "'.'" in content or '"."' in content


def test_r2_21_lsdir_failure_writes_operation_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-21 & 附录 B.3: lsdir 定向刷新异常必须落库到 operation_logs(module='lsdir_cache', status='failed')。"""
    monkeypatch.setattr(
        drive_account_lsdir_scan,
        "_load_scan_account_context",
        lambda *_a, **_kw: None,
    )
    with pytest.raises(RuntimeError):
        drive_account_lsdir_scan.refresh_drive_account_lsdir_paths(
            999999,
            savepath="/媒体库",
            relative_dir_paths=None,
            source="test_r2_21",
        )
    with SessionLocal() as db:
        row = (
            db.execute(
                select(OperationLog)
                .where(
                    OperationLog.module == "lsdir_cache",
                    OperationLog.status == "failed",
                    OperationLog.target_id == "999999",
                )
                .order_by(OperationLog.id.desc())
            )
            .scalars()
            .first()
        )
        assert row is not None
        assert "unavailable" in (row.error_message or "")


def test_f055_outbound_proxy_crud_masking_ssrf_and_no_proxy() -> None:
    """F-055: 出站代理配置、密码脱敏保留、SSRF 拦截、作用域与内网 no_proxy 放行。"""
    client = TestClient(app)
    headers = _admin_headers()

    # SSRF 云元数据拦截
    r_bad = client.put(
        "/api/outbound/proxy",
        headers=headers,
        json={"enabled": True, "url": "http://169.254.169.254:80"},
    )
    assert r_bad.status_code == 400

    # 保存合法代理（LAN OpenClash）
    r_put = client.put(
        "/api/outbound/proxy",
        headers=headers,
        json={
            "enabled": True,
            "url": "http://192.168.9.123:7890",
            "username": "alice",
            "password": "super-secret-password",
            "scope": ["drive_api", "tmdb"],
            "no_proxy": ["127.0.0.1", "localhost", "192.168.0.0/16"],
            "timeout_s": 12,
        },
    )
    assert r_put.status_code == 200
    body = r_put.json()
    assert body["password"] == "***"
    assert body["has_password"] is True

    # 再次提交 *** 不丢失原密码
    r_put2 = client.put(
        "/api/outbound/proxy",
        headers=headers,
        json={"enabled": True, "url": "socks5://192.168.9.123:7891", "password": "***"},
    )
    assert r_put2.status_code == 200
    with SessionLocal() as db:
        raw = outbound.load_outbound_proxy_config(db)
        assert raw["password"] == "super-secret-password"
        # 作用域匹配 + 内网放行
        assert outbound.build_proxies("drive_api", target_url="https://pan.quark.cn/api", db=db) is not None
        assert outbound.build_proxies("ai", target_url="https://api.openai.com/v1", db=db) is None
        assert outbound.build_proxies("drive_api", target_url="http://192.168.9.117:8096/emby", db=db) is None

    r_egress = client.get("/api/outbound/egress", headers=headers)
    assert r_egress.status_code == 200
    assert r_egress.json()["mode"] == "proxy"

    # 清理关闭代理，避免影响其它测试
    client.put("/api/outbound/proxy", headers=headers, json={"enabled": False})


def test_f057_strm_prefix_audit_and_rewrite(tmp_path: Path) -> None:
    """F-057: .strm 地址审计、dry-run、原地替换 + ZIP 备份 + 幂等。"""
    strm_dir = tmp_path / "strm"
    f1 = strm_dir / "电影" / "沙丘2 (2024)" / "沙丘2.2024.strm"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("http://192.168.9.117:5116/dl/quark/电影/沙丘2%20%282024%29/沙丘2.2024.mkv", encoding="utf-8")

    with SessionLocal() as db:
        audit_res = dl302_strm.audit_strm_prefixes(db, root_dir=str(strm_dir))
        assert audit_res["total_files"] == 1
        assert audit_res["entries"][0]["base"] == "http://192.168.9.117:5116"

        # Dry-run 不改盘
        dry = dl302_strm.rewrite_strm_prefix(
            db,
            new_prefix="http://192.168.9.200:5116",
            root_dir=str(strm_dir),
            dry_run=True,
            backup=True,
        )
        assert dry["ok"] is True
        assert dry["changed"] == 1
        assert "192.168.9.117:5116" in f1.read_text(encoding="utf-8")

        # 正式替换 + ZIP 备份
        applied = dl302_strm.rewrite_strm_prefix(
            db,
            new_prefix="http://192.168.9.200:5116",
            root_dir=str(strm_dir),
            dry_run=False,
            backup=True,
        )
        assert applied["ok"] is True
        assert applied["changed"] == 1
        assert applied["backup_path"] and Path(applied["backup_path"]).exists()
        with zipfile.ZipFile(applied["backup_path"], "r") as zf:
            assert len(zf.namelist()) == 1
        assert (
            f1.read_text(encoding="utf-8")
            == "http://192.168.9.200:5116/dl/quark/电影/沙丘2%20%282024%29/沙丘2.2024.mkv"
        )

        # 幂等复跑
        again = dl302_strm.rewrite_strm_prefix(
            db,
            new_prefix="http://192.168.9.200:5116",
            root_dir=str(strm_dir),
            dry_run=False,
            backup=False,
        )
        assert again["changed"] == 0
        assert again["unchanged"] == 1
        db.commit()


def test_f059_redundant_validation_and_size_safety(tmp_path: Path) -> None:
    """F-059: 冗余区路径重叠拒绝、同名同大小移入 /冗余、同名不同大小标 needs_confirm。"""
    # 安全红线 1：重叠路径必须报错
    with pytest.raises(ValueError):
        applier.validate_redundant_root("/媒体库/_冗余", source_root="/转存", target_root="/媒体库")
    assert applier.validate_redundant_root("/冗余", source_root="/转存", target_root="/媒体库") == "/冗余"

    # 模拟适配器：目标存在同名文件（大小 10000）
    moved_calls: list[tuple[list[str], str]] = []
    renamed_calls: list[tuple[str, str]] = []

    class FakeAdapter:
        def get_fids(self, paths):
            return [{"file_path": p, "fid": f"fid:{p}"} for p in paths]

        def mkdir(self, parent_fid, name):
            return {"code": 0, "data": {"fid": f"{parent_fid}/{name}"}}

        def ls_dir(self, pdir_fid, max_items=0):
            if "媒体库" in str(pdir_fid):
                return {"data": {"list": [{"fid": "exist1", "file_name": "Movie.2024.mkv", "dir": False, "size": 10000}]}}
            return {"data": {"list": []}}

        def rename(self, fid, new_name):
            renamed_calls.append((fid, new_name))
            return {"code": 0, "data": {"fid": fid}}

        def move_files(self, fids, to_fid):
            moved_calls.append((list(fids), str(to_fid)))
            return {"code": 0}

    adapter = FakeAdapter()
    # 同名不同大小（差 >1%）→ needs_confirm，不移动
    diff_res = applier.execute_item(
        adapter,
        fid="src1",
        origin_name="Movie.2024.mkv",
        target_name="Movie.2024.mkv",
        rel_dir="电影",
        target_root="/媒体库",
        conflict_policy="redundant",
        dry_run=False,
        source_size=20000,
        redundant_root="/冗余",
    )
    assert diff_res.status == "needs_confirm"
    assert not moved_calls

    # 同名同大小（±1% 内）→ 移入 /冗余/YYYY-MM/电影/Movie.2024.mkv.dup-src2
    same_res = applier.execute_item(
        adapter,
        fid="src2abcdef",
        origin_name="Movie.2024.mkv",
        target_name="Movie.2024.mkv",
        rel_dir="电影",
        target_root="/媒体库",
        conflict_policy="redundant",
        dry_run=False,
        source_size=10050,
        redundant_root="/冗余",
    )
    assert same_res.status == "redundant"
    assert ".dup-src2abcd" in (same_res.dest_path or "")
    assert len(moved_calls) == 1


def test_f060_strm_sync_full_and_incremental_prune_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-060: 全量同步默认不删旧文件、勾选 prune_orphans 才删；增量合并 manifest 绝不删。"""
    strm_root = tmp_path / "strm_sync"
    strm_root.mkdir(parents=True, exist_ok=True)
    # 预先写入一个孤儿 .strm 并登记在 manifest 中
    orphan = strm_root / "电影" / "旧片.strm"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text("http://127.0.0.1:5116/dl/quark/电影/旧片.mkv", encoding="utf-8")
    manifest = strm_root / ".cloudautostrm-strm-independent.json"
    # 兼容实际 manifest 文件名（以 _MANIFEST_PREFIX 为准）
    manifest = strm_root / f"{dl302_strm._MANIFEST_PREFIX}independent.json"
    manifest.write_text('["电影/旧片.strm"]', encoding="utf-8")

    monkeypatch.setattr(
        dl302_strm,
        "load_effective_strm_config",
        lambda _db, mode=None: {
            "strm_enabled": True,
            "strm_mode": "independent",
            "strm_layout": "flat",
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5116",
            "strm_include_cas_root_dir": False,
            "strm_source_priority": "video_first",
            "cas_root_dir": None,
        },
    )
    monkeypatch.setattr(dl302_strm, "list_strm_source_accounts", lambda _db: [])

    with SessionLocal() as db:
        # 1. 全量同步默认 prune_orphans=False → 保留旧片.strm
        r_full_keep = dl302_strm.run_strm_sync(
            db, mode="full", prune_orphans=False, refresh_first=False, trigger="test"
        )
        assert r_full_keep["ok"] is True
        assert r_full_keep["pruned"] == 0
        assert orphan.exists()

        # 2. 增量同步绝不删除
        r_inc = dl302_strm.run_strm_sync(
            db, mode="incremental", prune_orphans=True, refresh_first=False, trigger="test"
        )
        assert r_inc["ok"] is True
        assert r_inc["pruned"] == 0
        assert orphan.exists()

        # 3. D-25: 全量同步若 refresh_first=False，即使 prune_orphans=True 也会降级禁删
        r_full_stale = dl302_strm.run_strm_sync(
            db, mode="full", prune_orphans=True, refresh_first=False, trigger="test"
        )
        assert r_full_stale["ok"] is True
        assert r_full_stale["prune_orphans"] is False
        assert r_full_stale["prune_downgraded_reason"] == "stale_cache_without_refresh"
        assert orphan.exists()

        # 4. 全量同步显式勾选 prune_orphans=True 且 refresh_first=True → 清理真孤儿并留 manifest 备份
        r_full_prune = dl302_strm.run_strm_sync(
            db, mode="full", prune_orphans=True, refresh_first=True, trigger="test"
        )
        assert r_full_prune["ok"] is True
        assert r_full_prune["pruned"] == 1
        assert not orphan.exists()
        assert list(strm_root.glob("*.bak-*"))
        db.commit()


def test_f061_offline_settle_scans_and_incomplete_filter() -> None:
    """F-061: 离线磁力目录过滤未完成后缀与 sample，且按 fingerprint 维护 stable_scans。"""
    assert scanner.is_video_name("movie.mkv.part", scanner.DEFAULT_VIDEO_EXTS) is False
    assert scanner.is_video_name("movie.mkv.!qb", scanner.DEFAULT_VIDEO_EXTS) is False
    assert scanner.is_video_name("movie.mkv.td", scanner.DEFAULT_VIDEO_EXTS) is False
    assert scanner.is_offline_bt_junk("sample.mp4", "Movie/sample") is True

    # 连续扫描停稳计数演进
    size_box = {"size": 100}

    class FakeOfflineAdapter:
        def get_fids(self, paths):
            return [{"file_path": p, "fid": "root_off"} for p in paths]

        def ls_dir(self, _fid, max_items=0):
            return {
                "data": {
                    "list": [
                        {"fid": "f_grow", "file_name": "Show.S01E01.mkv", "dir": False, "size": size_box["size"], "updated_at": "1"},
                        {"fid": "f_part", "file_name": "Show.S01E02.mkv.part", "dir": False, "size": 500, "updated_at": "1"},
                        {"fid": "f_zero", "file_name": "Zero.S01E03.mkv", "dir": False, "size": 0, "updated_at": "1"},
                    ]
                }
            }

    with SessionLocal() as db:
        src = MonitorSource(
            name="v260_offline_test",
            source_type="offline",
            account_name="fake_acc",
            dir_path="/离线磁力",
            recursive=True,
            poll_seconds=300,
            settle_scans=2,
            enabled=True,
        )
        db.add(src)
        db.flush()
        try:
            # 第 1 次扫描：新增，stable_scans=0；.part 与 0 字节被过滤
            o1 = scanner.scan_source(db, src, FakeOfflineAdapter(), root_fid="root_off")
            assert o1.scanned_files == 1
            rec = o1.seen[0]
            assert rec.stable_scans == 0

            # 第 2 次扫描：体积增长 → 仍在下载，stable_scans 仍为 0
            size_box["size"] = 200
            o2 = scanner.scan_source(db, src, FakeOfflineAdapter(), root_fid="root_off")
            assert o2.seen[0].stable_scans == 0

            # 第 3、4 次扫描：体积稳定 → stable_scans 递增至 1、2（满足 settle_scans=2）
            o3 = scanner.scan_source(db, src, FakeOfflineAdapter(), root_fid="root_off")
            assert o3.seen[0].stable_scans == 1
            o4 = scanner.scan_source(db, src, FakeOfflineAdapter(), root_fid="root_off")
            assert o4.seen[0].stable_scans == 2
        finally:
            db.rollback()


def test_f042_and_f045_and_redundant_api_endpoints() -> None:
    """F-042 通知渠道/模板、F-045 追剧进度视图与 F-059 冗余区接口烟雾校验。"""
    client = TestClient(app)
    headers = _admin_headers()

    r_ch = client.get("/api/notifications/channels", headers=headers)
    assert r_ch.status_code == 200 and "channels" in r_ch.json()

    r_tpl = client.get("/api/notifications/templates", headers=headers)
    assert r_tpl.status_code == 200 and "events" in r_tpl.json()
    tpl = r_tpl.json()
    tpl["quiet_hours_enabled"] = True
    r_tpl_put = client.put("/api/notifications/templates", headers=headers, json=tpl)
    assert r_tpl_put.status_code == 200 and r_tpl_put.json()["quiet_hours_enabled"] is True

    r_prog = client.get("/api/tasks/progress-summary", headers=headers)
    assert r_prog.status_code == 200
    assert "summary" in r_prog.json() and "items" in r_prog.json()

    r_red = client.get("/api/monitor-organize/redundant/stats", headers=headers)
    assert r_red.status_code == 200 and "files" in r_red.json()

    r_items = client.get("/api/monitor-organize/redundant/items?page=1&page_size=20", headers=headers)
    assert r_items.status_code == 200 and "items" in r_items.json()

    # 越界分页拒绝 422
    assert client.get("/api/monitor-organize/redundant/items?page=0&page_size=9999", headers=headers).status_code == 422
