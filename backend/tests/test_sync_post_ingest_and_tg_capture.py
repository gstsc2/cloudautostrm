"""回归测试：跨盘同步后置缓存刷新 + PostIngestPipeline 全链路联动，以及 TG 丢链接去 `[TG] ` 前缀。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker


def test_dl302_sync_post_refresh_allows_static_path_and_enqueues_post_ingest(monkeypatch):
    """原生跨盘同步落盘后必须：
    1. 传 allow_static_path_rescan=True & trigger_strm=False 刷新目标目录缓存（静态媒体库目录不被静默跳过）；
    2. 调 notify_mutation(write_through_done=True, invalidate_adapter_cache=True, wake_monitor=True)；
    3. 统一入队 PostIngestPipeline（STRM + Sidecar + NFO + 媒体库刷库 + CAS + Prewarm）。
    """
    from app.extensions.runtime import sync_executor_dl302 as mod
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.services import cache_freshness_coordinator, post_ingest_pipeline

    refresh_calls: list[dict] = []
    notify_calls: list[dict] = []
    enqueued_reqs: list[object] = []

    def _fake_refresh(account_id: int, **kwargs):
        refresh_calls.append({"account_id": account_id, **kwargs})
        return SimpleNamespace(scanned_dirs=3, cached_items=12)

    def _fake_notify(account, paths, **kwargs):
        notify_calls.append({"account": account, "paths": list(paths), **kwargs})
        return {"ok": True}

    def _fake_enqueue(req):
        enqueued_reqs.append(req)
        return {"ok": True, "queued": True, "key": f"{req.storage_kind}:{req.account_id}"}

    monkeypatch.setattr(mod, "refresh_drive_account_lsdir_paths", _fake_refresh)
    monkeypatch.setattr(cache_freshness_coordinator, "notify_mutation", _fake_notify)
    monkeypatch.setattr(post_ingest_pipeline.post_ingest_pipeline, "enqueue", _fake_enqueue)

    executor = mod.Dl302SyncExecutor(db=None)  # type: ignore[arg-type]
    target = mod.Dl302Endpoint(
        type="netdisk",
        path="/Emby/电影",
        drive_type="115",
        account_id=7,
        account_name="115主力",
    )
    items = [
        SimpleNamespace(status="done", dst_path="/Emby/电影/阿凡达/Avatar.mkv"),
        SimpleNamespace(status="done", dst_path="/Emby/电影/沙丘/Dune.mkv"),
        SimpleNamespace(status="failed", dst_path="/Emby/电影/失败片/Bad.mkv"),
    ]
    log = ExecutionLog()

    executor._trigger_post_sync_lsdir_refresh(
        target=target,
        items=items,
        log=log,
        allow_in_pytest=True,
    )

    assert len(refresh_calls) == 1
    rc = refresh_calls[0]
    assert rc["account_id"] == 7
    assert rc["savepath"] == "/Emby/电影"
    assert rc["relative_dir_paths"] == ["沙丘", "阿凡达"]
    assert rc["allow_static_path_rescan"] is True
    assert rc["trigger_strm"] is False

    assert len(notify_calls) == 1
    nc = notify_calls[0]
    assert nc["write_through_done"] is True
    assert nc["invalidate_adapter_cache"] is True
    assert nc["wake_monitor"] is True
    assert nc["paths"] == ["/Emby/电影", "/Emby/电影/沙丘", "/Emby/电影/阿凡达"]

    assert len(enqueued_reqs) == 1
    req = enqueued_reqs[0]
    assert req.account_id == 7
    assert req.storage_kind == "cloud"
    assert req.trigger == "sync_executor"
    assert req.want_strm is True
    assert req.want_sidecar is True
    assert req.want_nfo is True
    assert req.want_media_refresh is True
    assert req.want_cas is True
    assert req.want_prewarm is True
    assert req.changed_paths == ["/Emby/电影", "/Emby/电影/沙丘", "/Emby/电影/阿凡达"]
    assert req.cas_file_paths == ["/Emby/电影/阿凡达/Avatar.mkv", "/Emby/电影/沙丘/Dune.mkv"]
    assert "后置入库联动: 已入队" in log.render()


def test_dl302_sync_post_refresh_failure_still_marks_dirty_and_enqueues_post_ingest(monkeypatch):
    """同步后立即刷缓存抛错时，必须降级标记脏目录（write_through_done=False）并继续入队 PostIngestPipeline 自愈。"""
    from app.extensions.runtime import sync_executor_dl302 as mod
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.services import cache_freshness_coordinator, post_ingest_pipeline

    notify_calls: list[dict] = []
    enqueued_reqs: list[object] = []

    def _boom_refresh(account_id: int, **kwargs):
        raise RuntimeError("scan busy")

    monkeypatch.setattr(mod, "refresh_drive_account_lsdir_paths", _boom_refresh)
    monkeypatch.setattr(
        cache_freshness_coordinator,
        "notify_mutation",
        lambda acc, paths, **kw: notify_calls.append({"paths": list(paths), **kw}),
    )
    monkeypatch.setattr(
        post_ingest_pipeline.post_ingest_pipeline,
        "enqueue",
        lambda req: (enqueued_reqs.append(req), {"ok": True, "queued": True, "key": "cloud:9"})[1],
    )

    executor = mod.Dl302SyncExecutor(db=None)  # type: ignore[arg-type]
    target = mod.Dl302Endpoint(type="netdisk", path="/影视/剧集", drive_type="cloud189", account_id=9, account_name="天翼")
    log = ExecutionLog()

    executor._trigger_post_sync_lsdir_refresh(
        target=target,
        items=[SimpleNamespace(status="done", dst_path="/影视/剧集/新剧/E01.mkv")],
        log=log,
        allow_in_pytest=True,
    )

    assert len(notify_calls) == 1
    assert notify_calls[0]["write_through_done"] is False
    assert notify_calls[0]["invalidate_adapter_cache"] is True
    assert len(enqueued_reqs) == 1
    assert enqueued_reqs[0].want_strm is True
    assert enqueued_reqs[0].want_media_refresh is True


def test_dl302_sync_pre_refresh_allows_static_path_without_premature_strm(monkeypatch):
    """同步前预刷目录缓存必须允许静态目录重扫且禁提前触发 STRM（trigger_strm=False）。"""
    from app.extensions.runtime import sync_executor_dl302 as mod
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.services import cache_freshness_coordinator, cas_automation

    calls: list[dict] = []
    monkeypatch.setattr(
        mod,
        "refresh_drive_account_lsdir_paths",
        lambda account_id, **kw: (calls.append({"account_id": account_id, **kw}), SimpleNamespace(scanned_dirs=1, cached_items=5))[1],
    )
    monkeypatch.setattr(cache_freshness_coordinator, "notify_mutation", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(cas_automation, "enqueue_cas_auto_paths", lambda *a, **kw: {"ok": True})

    executor = mod.Dl302SyncExecutor(db=None)  # type: ignore[arg-type]
    ep = mod.Dl302Endpoint(type="netdisk", path="/Emby/电影", drive_type="115", account_id=3, account_name="115A")
    cancel_checker = SimpleNamespace(raise_if_cancelled=lambda: None)

    executor._refresh_netdisk_endpoint(
        endpoint=ep,
        recursive=False,
        label="目标端",
        log=ExecutionLog(),
        cancel_checker=cancel_checker,
        persist_state=lambda: None,
    )

    assert len(calls) == 1
    assert calls[0]["allow_static_path_rescan"] is True
    assert calls[0]["trigger_strm"] is False


def test_local_and_openlist_sync_executor_enqueues_post_ingest(monkeypatch):
    """本地与 OpenList 同步完成后应按目标类型入队 PostIngestPipeline 触发媒体库刷库（无变更时跳过）。"""
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.extensions.runtime.sync_executor import Endpoint, SyncExecutor
    from app.services import post_ingest_pipeline

    enqueued: list[object] = []
    monkeypatch.setattr(
        post_ingest_pipeline.post_ingest_pipeline,
        "enqueue",
        lambda req: (enqueued.append(req), {"ok": True, "queued": True, "key": "local:0"})[1],
    )

    ex = SyncExecutor(db=None)  # type: ignore[arg-type]

    # 1) 本地目标：复制 + 删除，开启 NFO + 媒体库刷库
    local_target = Endpoint(type="local", path="/media/movies")
    res_local = ex._trigger_post_sync_ingest(
        target=local_target,
        actions=[
            {"kind": "copy", "dst": local_target, "dst_rel": "Avatar/Avatar.mkv"},
            {"kind": "delete", "dst": local_target, "dst_rel": "Old/old.mkv"},
        ],
        stats={"copied_files": 1, "deleted_files": 1},
        log=ExecutionLog(),
        allow_in_pytest=True,
    )
    assert res_local["queued"] is True
    assert len(enqueued) == 1
    req_l = enqueued[0]
    assert req_l.storage_kind == "local"
    assert req_l.trigger == "sync_executor_local"
    assert req_l.want_nfo is True
    assert req_l.want_media_refresh is True
    assert req_l.want_strm is False
    assert req_l.changed_paths == ["/media/movies/Avatar/Avatar.mkv"]
    assert req_l.removed_paths == ["/media/movies/Old/old.mkv"]

    # 2) OpenList 目标：仅触发媒体库刷新（不强跑本地 NFO）
    ol_target = Endpoint(type="openlist", path="/115/影视")
    res_ol = ex._trigger_post_sync_ingest(
        target=ol_target,
        actions=[{"kind": "copy", "dst": ol_target, "dst_rel": "Show/E01.mkv"}],
        stats={"copied_files": 1, "deleted_files": 0},
        log=ExecutionLog(),
        allow_in_pytest=True,
    )
    assert res_ol["queued"] is True
    assert len(enqueued) == 2
    req_o = enqueued[1]
    assert req_o.trigger == "sync_executor_openlist"
    assert req_o.want_nfo is False
    assert req_o.want_media_refresh is True

    # 3) 无变更跳过
    res_noop = ex._trigger_post_sync_ingest(
        target=local_target,
        actions=[],
        stats={"copied_files": 0, "deleted_files": 0},
        log=ExecutionLog(),
        allow_in_pytest=True,
    )
    assert res_noop["queued"] is False
    assert len(enqueued) == 2


def test_telegram_capture_share_task_has_no_tg_prefix_and_strips_label_prefix(tmp_path: Path):
    """Telegram 丢链接捕获建任务不再加 `[TG] ` 前缀，且清理转发消息常见的 `名称：`/`片名：` 前缀。"""
    from app.db.base import Base
    import app.models  # noqa: F401
    from app.models.drive_account import DriveAccount
    from app.models.task import Task
    from app.services import telegram_capture

    db_file = tmp_path / "tg_capture_prefix.db"
    eng = sa.create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    Base.metadata.create_all(eng)
    SessionCls = sessionmaker(bind=eng, autocommit=False, autoflush=False, future=True)
    try:
        with SessionCls() as db:
            acc = DriveAccount(name="夸克", drive_type="quark", cookie="ct=1", enabled=True)
            db.add(acc)
            db.commit()

            telegram_capture.save_capture_config(
                db,
                {
                    "auto_save_enabled": True,
                    "auto_execute_share": False,
                    "share_savepath": "/影视/电影",
                },
            )
            db.commit()

            r1 = telegram_capture.process_captured_message(
                db,
                source="bot_dm",
                chat_id="1001",
                chat_title="管理员私聊",
                message_id="m1",
                text="企鹅课 https://pan.quark.cn/s/3149d3bd64d5",
            )
            r2 = telegram_capture.process_captured_message(
                db,
                source="bot_dm",
                chat_id="1001",
                chat_title="管理员私聊",
                message_id="m2",
                text="名称：多喜一家人 https://pan.quark.cn/s/17232eb62124",
            )
            db.commit()

            t1 = db.get(Task, int(r1["results"][0]["task_id"]))
            t2 = db.get(Task, int(r2["results"][0]["task_id"]))
            assert t1 is not None and t1.taskname == "企鹅课"
            assert t2 is not None and t2.taskname == "多喜一家人"
            assert not t1.taskname.startswith("[TG]")
            assert not t2.taskname.startswith("[TG]")
    finally:
        eng.dispose()
