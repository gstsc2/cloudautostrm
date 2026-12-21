"""Opt-in STRM publication. Transport selection ends before the first write."""

from contextlib import ExitStack
import logging
import os
from pathlib import Path

import httpx
from sqlalchemy import select

from app.core.net_safety import validate_strm_root_path
from app.core.settings import settings
from app.models.system_config import SystemConfig

from .cache_stream import plans_for
from .contracts import MAX_ITEMS, NeedsResync
from .delivery import fingerprint, oss_writer, plan_key, quarantine_candidates, stream_accounts
from .identity import get_or_create_db_identity
from .source_index import source_index
from .uds_client import DEFAULT_SOCKET, InvalidAck, StrmUdsClient


def is_strm_v2_enabled(db) -> bool:
    if os.getenv("CASX_STRM_V2_ENGINE") == "1":
        return True
    if db is None:
        return False
    return db.scalar(select(SystemConfig.config_json).where(
        SystemConfig.config_key == "strm_v2_engine_enabled").execution_options(autoflush=False)) == "1"


def _socket_exists():
    path = (os.getenv("DATAPLANE_UDS_ADDR") or DEFAULT_SOCKET).removeprefix("unix://")
    return Path(path).is_socket()


def get_strm_v2_diagnostics(db) -> dict:
    """No writes, identity initialization, path disclosure or token-bearing payloads."""
    enabled = is_strm_v2_enabled(db)
    result = dict(enabled=enabled, engine="oss" if enabled else "disabled", needs_resync=None)
    if enabled and _socket_exists():
        try:
            with StrmUdsClient(timeout=0.5) as client:
                data = client.get_status()
            result.update(engine="go", needs_resync=client.needs_resync)
            for key in ("pending", "accepted", "ignored", "quarantined"):
                if type(data.get(key)) is int:
                    result[key] = data[key]
        except (httpx.ConnectError, httpx.ConnectTimeout):
            result["engine"] = "oss"
        except (httpx.HTTPError, ValueError, InvalidAck):
            result["engine"] = "unavailable"
    return result


def _connect(stack, client, root):
    if client is None:
        if not _socket_exists():
            return None
        client = stack.enter_context(StrmUdsClient())
    try:
        status = client.get_status()
        if status.get("root_dir", str(root)) != str(root):
            raise InvalidAck("数据面 STRM 根目录与配置不匹配")
    except (httpx.ConnectError, httpx.ConnectTimeout):
        logging.getLogger(__name__).info("STRM 套接字不可用，使用本地写入")
        return None
    return client


def publish_projected_stream(
    db, *, config=None, accounts=None, all_accounts=None, client=None, checkpoint_dir=None,
    batch_size=MAX_ITEMS, page_size=MAX_ITEMS, since=None, previous_scope=None, paths=None, cancel_event=None, progress=None,
    scan_complete=True, orphan_candidates=None, lookup=None, moved_since_scan=None, commit_identity=True,
) -> dict:
    """Publish eligible media, optionally narrowing normal delivery to a time or path window.

    A reset always discards filters and rebuilds every eligible account. Orphan inputs
    must be retired, versioned engine entries keyed by account, never inferred filenames.
    """
    from app.services import dl302_strm as strm

    if not 1 <= page_size <= MAX_ITEMS or not 1 <= batch_size <= MAX_ITEMS:
        raise ValueError("STRM 每页及每批必须为 1 到 512 条")
    config = dict(config if config is not None else strm.load_effective_strm_config(db))
    root = Path(validate_strm_root_path(str(config.get("strm_root_dir") or "/strm")))
    config["strm_root_dir"] = str(root)
    config.setdefault("strm_mode", "independent")
    if not config.get("strm_prefix_url"):
        raise ValueError("STRM 前缀 URL 为空")
    state = Path(checkpoint_dir) if checkpoint_dir else Path(settings.resolved_app_data_dir) / "strm-engine" / "publisher"
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (state, *state.parents)):
        raise PermissionError("STRM 断点目录不能经过链接")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    identity = get_or_create_db_identity(db, commit=commit_identity)
    selected = list(accounts if accounts is not None else strm.list_strm_source_accounts(db))
    plans = list(plans_for(db, selected, config))
    common = dict(state=state, batch_size=batch_size, page_size=page_size, cancel_event=cancel_event,
                  progress=progress)
    with ExitStack() as stack:
        client = _connect(stack, client, root)
        target = "go" if client is not None else "oss"
        scope_key = fingerprint(identity, target, config, [plan_key(plan) for plan in plans])
        if previous_scope is not None and previous_scope != scope_key:
            since = None
        index = stack.enter_context(source_index(state / (fingerprint(identity, target, str(root)) + ".sources")))
        common.update(scope_key=scope_key, index=index, scan_complete=scan_complete)
        if client is None:
            apply = stack.enter_context(oss_writer(root, state, identity, index))
            return stream_accounts(db, plans, identity, config, apply=apply, engine="oss", snapshot=False,
                                   since=since, paths=paths, cleanup=None, **common)
        cleanup = None
        if (scan_complete and orphan_candidates and lookup and moved_since_scan
                and since is None and paths is None):
            cleanup = quarantine_candidates(client, orphan_candidates, lookup, moved_since_scan)
        if not client.needs_resync:
            try:
                return stream_accounts(db, plans, identity, config, apply=client.apply_batch, engine="go",
                                       snapshot=False, since=since, paths=paths, cleanup=cleanup, **common)
            except NeedsResync:
                client.needs_resync = True

        if not scan_complete:
            raise NeedsResync("扫描未完成，继续冻结孤儿隔离")
        if all_accounts is None:
            full = {a.id: a for a in selected}
            full.update({a.id: a for a in strm.list_strm_source_accounts(db)})
            all_accounts = list(full.values())
        snapshot = list(plans_for(db, all_accounts, config))
        if not snapshot:
            raise NeedsResync("没有可重建的扫描范围")
        stats = stream_accounts(db, snapshot, identity, config, apply=client.apply_snapshot_batch,
                                engine="go", snapshot=True, since=None, paths=None, cleanup=None, **common)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("STRM 重建已取消")
        if not stats["incomplete"]:
            client.complete_resync(identity, expected_root_dir=str(root))
        return stats
