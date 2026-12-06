"""v2.32.0 自研 Python CAS 秒传引擎 + .cas 多源故障转移 + D-5 幽灵插件清理 + AI 智能体全工具契约单测。"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import select

from app.core.deps import CurrentUser
from app.core.permissions import DRIVE_ACCOUNT_READ, TASK_READ, TASK_WRITE
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.plugin_loader import sync_plugin_definitions
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.plugin_config import PluginConfig
from app.models.plugin_definition import PluginDefinition
from app.services import cas_rapid_upload, cloud189_upload, dl2_redirect, native_cas
from app.services.ai_agent import tools as agent_tools


def _admin_user() -> CurrentUser:
    return CurrentUser(
        user=SimpleNamespace(id=1, username="admin", is_active=True),
        roles=["admin"],
        permissions={TASK_READ, TASK_WRITE, DRIVE_ACCOUNT_READ},
    )


def test_compute_stream_hashes_single_pass_exact():
    # 构造 10.5 MiB 测试流（跨越 10 MiB 分片边界与 128 KiB pre_sha1 边界）
    part1 = b"A" * (10 * 1024 * 1024)
    part2 = b"B" * (512 * 1024)
    full = part1 + part2
    chunks = [full[i:i + 256 * 1024] for i in range(0, len(full), 256 * 1024)]

    h = native_cas.compute_stream_hashes(chunks, expected_size=len(full))
    assert h.size == len(full)
    assert h.md5 == hashlib.md5(full).hexdigest()
    assert h.sha1 == hashlib.sha1(full).hexdigest()
    assert h.sha256 == hashlib.sha256(full).hexdigest()
    assert h.pre_sha1 == hashlib.sha1(full[:128 * 1024]).hexdigest()
    assert h.pre_md5 == hashlib.md5(full[:128 * 1024]).hexdigest()

    expected_slice = hashlib.md5(
        f"{hashlib.md5(part1).hexdigest().upper()}\n{hashlib.md5(part2).hexdigest().upper()}".encode("utf-8")
    ).hexdigest()
    assert h.slice_md5 == expected_slice


def test_cloud189_rapid_upload_hit_and_miss():
    fake_adapter = MagicMock()
    fake_adapter._session = MagicMock()
    fake_adapter._upload_session_key = "sk-test"

    with (
        patch.object(cloud189_upload, "_get_rsa_key", return_value=("PUB", "PK1")),
        patch.object(
            cloud189_upload,
            "_upload_api_get",
            side_effect=[
                {"code": "SUCCESS", "data": {"uploadFileId": "uf-1", "fileDataExists": 1}},
                {"code": "SUCCESS", "file": {"userFileId": "fid-rapid-189"}},
            ],
        ) as mock_api,
    ):
        hit = cloud189_upload.rapid_upload_file(
            fake_adapter,
            parent_folder_id="-11",
            file_name="demo.mkv",
            file_size=123456,
            file_md5="a" * 32,
            slice_md5="b" * 32,
        )
        assert hit["matched"] is True
        assert hit["file_id"] == "fid-rapid-189"
        assert mock_api.call_count == 2

    with (
        patch.object(cloud189_upload, "_get_rsa_key", return_value=("PUB", "PK1")),
        patch.object(
            cloud189_upload,
            "_upload_api_get",
            return_value={"code": "SUCCESS", "data": {"uploadFileId": "uf-2", "fileDataExists": 0}},
        ) as mock_api_miss,
    ):
        miss = cloud189_upload.rapid_upload_file(
            fake_adapter,
            parent_folder_id="-11",
            file_name="demo2.mkv",
            file_size=123456,
            file_md5="c" * 32,
            slice_md5="d" * 32,
        )
        assert miss["matched"] is False
        assert mock_api_miss.call_count == 1


def test_native_cas_e2e_fast_compute_and_dl2_failover(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(tmp_path / "dl302.db"))
    monkeypatch.setattr(native_cas, "get_local_cas_store_dir", lambda create=False: (tmp_path / "cas_store").mkdir(parents=True, exist_ok=True) or (tmp_path / "cas_store"))
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()

    acc_q = DriveAccount(
        name="夸克源",
        drive_type="quark",
        cookie="__pus=ok",
        config_json='{"cookie": "__pus=ok"}',
        enabled=True,
        is_default=True,
        priority=10,
    )
    acc_189 = DriveAccount(
        name="天翼备源",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=ok",
        config_json='{"cookie": "COOKIE_LOGIN_USER=ok"}',
        enabled=True,
        is_default=True,
        priority=5,
    )
    db_session.add_all([acc_q, acc_189])
    db_session.commit()
    db_session.refresh(acc_q)
    db_session.refresh(acc_189)

    sample_bytes = b"\x1a\x45\xdf\xa3" + b"X" * 4096
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc_q.id,
            full_path="/媒体库/电视剧/演示.S01E01.mkv",
            name="演示.S01E01.mkv",
            fid="fid_q_1",
            is_dir=False,
            size=len(sample_bytes),
        )
    )
    db_session.commit()

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.iter_content.return_value = [sample_bytes]
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = None

    fake_link = dl2_redirect.DirectLink(
        url="https://dl.quark.example/demo.mkv",
        fid="fid_q_1",
        account_name="夸克源",
        mode="proxy",
        account_id=acc_q.id,
        size=len(sample_bytes),
    )

    from contextlib import contextmanager

    @contextmanager
    def _fake_session_local():
        yield db_session

    fake_sess = MagicMock()
    fake_sess.__enter__.return_value = fake_sess
    fake_sess.__exit__.return_value = None
    fake_sess.get.return_value = fake_resp

    with (
        patch("app.db.session.SessionLocal", side_effect=_fake_session_local),
        patch.object(dl2_redirect, "resolve_direct_link", return_value=fake_link),
        patch.object(native_cas.requests, "Session", return_value=fake_sess),
        patch.object(AdapterFactory, "create_adapter", return_value=MagicMock()),
        patch.object(
            cas_rapid_upload,
            "attempt_rapid_upload",
            return_value=cas_rapid_upload.RapidUploadResult(
                drive_type="cloud189",
                matched=True,
                file_id="fid_189_rapid",
                remote_path="/cas/电视剧/演示.S01E01.mkv",
            ),
        ),
    ):
        from app.schemas.dl302_settings import DL302CASTaskItemOut, DL302CASTaskOut

        task1 = native_cas.submit_native_cas_task(
            db_session,
            account=acc_q,
            base_paths=["/媒体库"],
            cas_root_dir="/cas",
            fast_compute=False,
            run_async=False,
        )
        assert task1["status"] == "done"
        assert DL302CASTaskOut(**task1).status == "done"
        assert task1["done_items"] == 1
        assert fake_sess.get.call_count == 1
        items = native_cas.list_native_cas_task_items(str(task1["task_id"]))
        assert items[0]["rapid_drive_types"] == "cloud189"
        assert DL302CASTaskItemOut(**items[0]).status == "done"

        # 第二次 fast_compute=True 命中 cas_hash_cache，零下载
        task2 = native_cas.submit_native_cas_task(
            db_session,
            account=acc_q,
            base_paths=["/媒体库"],
            cas_root_dir="/cas",
            fast_compute=True,
            run_async=False,
        )
        assert task2["status"] == "done"
        assert fake_sess.get.call_count == 1  # 未触发第二次下载！

        # 验证本地 .cas 清单与 /dl2/cas/... 多源故障转移（189 优先失败时自动切回 quark 源）
        cas_file = tmp_path / "cas_store" / "cas" / "电视剧" / "演示.S01E01.mkv.cas"
        assert cas_file.exists()
        manifest = json.loads(cas_file.read_text(encoding="utf-8"))
        assert len(manifest["sources"]) == 2

        # 模拟 189 挂掉、自动 failover 到 quark 源
        def _fake_resolve(db, acc, dkey, path, **kwargs):
            if dkey == "189":
                raise dl2_redirect.Dl2UpstreamError("189 temp 403")
            return fake_link

        with patch.object(dl2_redirect, "_resolve_drive_link", side_effect=_fake_resolve):
            resolved, state, _, _ = dl2_redirect.resolve_for_redirect(
                db_session, "cas", "cas/电视剧/演示.S01E01.mkv.cas"
            )
            assert state == "miss"
            assert resolved.fid == "fid_q_1"


def test_d5_ghost_builtin_plugins_cleaned_and_custom_preserved(db_session):
    # 模拟仓内已删除的旧内置插件残留 + 缺失文件的自定义插件
    ghost_builtin = PluginDefinition(
        plugin_key="alist_strm",
        module_name="alist_strm",
        source_type="py",
        installed=True,
    )
    ghost_custom = PluginDefinition(
        plugin_key="ghost_custom_demo",
        module_name="ghost_custom_demo",
        source_type="custom_py",
        installed=True,
    )
    db_session.add_all([ghost_builtin, ghost_custom])
    db_session.flush()
    db_session.add_all([
        PluginConfig(plugin_definition_id=ghost_builtin.id, enabled=True, priority=99, runtime_status="missing"),
        PluginConfig(plugin_definition_id=ghost_custom.id, enabled=True, priority=100, runtime_status="active"),
    ])
    db_session.commit()

    sync_plugin_definitions(db_session)
    db_session.commit()

    rem_builtin = db_session.execute(
        select(PluginDefinition).where(PluginDefinition.plugin_key == "alist_strm")
    ).scalars().first()
    rem_custom = db_session.execute(
        select(PluginDefinition).where(PluginDefinition.plugin_key == "ghost_custom_demo")
    ).scalars().first()

    assert rem_builtin is None
    assert rem_custom is not None
    assert rem_custom.installed is False
    assert rem_custom.config.enabled is False
    assert rem_custom.config.runtime_status == "missing"

    # v2.45.9: 内置插件已精简为仅保留 auto_unarchive 与 openlist，旧刷库/alist/aria2 不再暴露
    builtin_keys = {
        row.plugin_key
        for row in db_session.execute(
            select(PluginDefinition).where(PluginDefinition.source_type != "custom_py")
        ).scalars().all()
    }
    assert builtin_keys == {"auto_unarchive", "openlist"}


def test_ai_agent_read_only_tools_smoke(db_session, tmp_path, monkeypatch):
    """回归覆盖全部高频只读 AI 智能体工具，确保无函数名漂移、解包异常、ORM 字段漂移或参数签名不匹配。"""
    from app.models.monitor_organize_task import MonitorOrganizeTask
    from app.models.monitor_source import MonitorSource

    monkeypatch.setattr(native_cas.settings, "dl302_db_path", str(tmp_path / "dl302.db"))
    src = MonitorSource(name="测试源", source_type="drive", account_name="夸克", dir_path="/转存目录", enabled=True)
    db_session.add(src)
    db_session.flush()
    db_session.add(
        MonitorOrganizeTask(
            name="测试整理",
            source_id=src.id,
            target_root="/媒体库",
            mode="plan",
            action_type="move",
            enabled=True,
        )
    )
    db_session.commit()
    user = _admin_user()
    registry = agent_tools.TOOL_MAP

    read_cases = [
        ("list_monitor_organize", {}),
        ("identify_media_filename", {"file_name": "庆余年.S02E01.1080p.mkv", "use_tmdb": False, "use_ai": False}),
        ("check_strm_and_emby_health", {}),
        ("list_migrate_jobs", {"limit": 5}),
        ("list_drama_tasks", {}),
        ("manage_subreq_requests", {"action": "list"}),
        ("get_system_overview", {}),
        ("browse_drive_files", {}),
        ("query_operation_logs", {"limit": 5}),
        ("run_system_selfcheck", {"start_new": False}),
    ]
    for name, args in read_cases:
        spec = registry[name]
        out = spec.handler(db_session, user, args)
        assert isinstance(out, dict), f"{name} did not return dict"
        assert out.get("ok", True) is True, f"{name} returned error: {out}"
