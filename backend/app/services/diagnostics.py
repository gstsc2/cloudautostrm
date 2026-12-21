"""诊断模式与一键诊断包收集服务（零新表，复用 SystemConfig）。

能力：
1. 诊断模式开关（持久化到 SystemConfig，进程重启后自动恢复）：
   - 开启后将日志镜像写入 `<app_data_dir>/logs/diagnostic.log`（单文件 16 MB，保留 3 份备份，总上界 64 MB），
     并将日志级别提升至 DEBUG，同时保持终端 stdout handler 为 INFO（避免容器日志刷屏）；
   - 关闭后停止写入并恢复默认日志级别（INFO），保留已采集文件便于事后导出；
2. 一键收集并下载脱敏诊断包 ZIP（不清理原日志，支持重复下载）：
   - 包含 `system_info.json`、`recent_failures.json`、`config_snapshot.json` 与 `logs/` 下日志文件；
   - 所有配置值与异常文本均经过敏感字段过滤与 `mask_secrets` 脱敏；
3. 手动清理诊断日志：安全截断/删除 `logs/` 下的诊断日志文件。
"""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
import threading
from typing import Any
import zipfile

from sqlalchemy import desc, select, text
from sqlalchemy.orm import Session

from app.core.crypto import UndecryptableSentinel, decrypt_secret, is_encrypted, verify_encrypted_secret
from app.core.errors import conflict
from app.core.net_safety import is_secret_key, is_sensitive_text_key, scrub_sensitive_text
from app.core.settings import settings
from app.core.version import APP_VERSION
from app.models.audit_log import AuditLog
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.models.sync_execution import SyncExecution
from app.models.system_config import SystemConfig
from app.models.task_execution import TaskExecution
from app.services.account_write_coordinator import snapshot_active_writes
from app.services.background_jobs import background_job_manager
from app.services.cache_freshness_coordinator import snapshot_coordinator_stats
from app.services.outbound_probe_coordinator import outbound_probe_coordinator
from app.services.post_ingest_pipeline import post_ingest_pipeline
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

DIAGNOSTIC_CONFIG_KEY = "diagnostic_mode_config"
DIAGNOSTIC_LOG_FILENAME = "diagnostic.log"
DIAGNOSTIC_PLAYBACK_LOG_FILENAME = "diagnostic_playback.log"
MAX_FILE_BYTES = 16 * 1024 * 1024  # 单文件 16.0 MB
BACKUP_COUNT = 3  # 保留 3 个备份，总磁盘上界 64.0 MB
DISK_CAP_BYTES = MAX_FILE_BYTES * (BACKUP_COUNT + 1)
DEFAULT_BUNDLE_LOGS_CAP_BYTES = 12 * 1024 * 1024  # 默认打包最新 12 MB 日志（兼顾完整排障上下文与防反代 504）
BUNDLE_LOGS_CAP_BYTES = 128 * 1024 * 1024  # 显式全量导出上限 128 MB

_MANAGED_LOGGER_NAMES = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "app.access")
_SENSITIVE_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "cookie",
    "api_key",
    "apikey",
    "api_hash",
    "session_string",
    "session_key",
    "qywx_am",
    "qywx_key",
    "bark_push",
    "dd_bot_sign",
    "dd_bot",
    "bot_sign",
    "push_key",
    "sendkey",
    "sckey",
    "fskey",
    "deer_key",
    "igot_push",
    "corpsecret",
    "smtp_pass",
    "private",
    "webhook",
    "authorization",
    "auth",
    "aes_key",
    "bot_token",
    "passcode",
    "fernet",
    "pepper",
    "sign_key",
    "signing_key",
    "license",
    "installation_id",
    "device_key",
    "bduss",
    "stoken",
    "sson",
    "passkey",
    "lease_token",
    "reply_token",
)

_NUMERIC_TELEMETRY = frozenset({
    "auth_failures", "auth_alerts_sent", "auth_ms", "push_ok", "push_failed", "push_key_ready",
    "webhooks_sent", "webhooks_failed", "invalid_tokens_count", "has_token",
})

_LOCK = threading.Lock()
_BUNDLE_LOCK = threading.Lock()
_BUNDLE_LOCK_TIMEOUT_S = 30.0
_ACTIVE_HANDLER: RotatingFileHandler | None = None
_DIAGNOSTIC_ENABLED = False
_DEFAULT_LEVEL_NAME = (os.getenv("LOG_LEVEL") or ("DEBUG" if os.getenv("DEBUG", "").strip().lower() in {"1", "true", "yes", "on"} else "INFO")).strip().upper() or "INFO"
_STREAM_CHUNK_BYTES = 256 * 1024
_MAX_LOG_RECORD_BYTES = 1024 * 1024
_LOG_RECORD_START = re.compile(rb"(?m)^(?:\d{4}-\d\d-\d\d[ T]|(?:INFO|DEBUG|WARN(?:ING)?|ERROR|CRITICAL)\s)")


def _is_sensitive_key(key: str) -> bool:
    raw = str(key or "").strip()
    if not raw:
        return False
    if is_secret_key(raw) or is_sensitive_text_key(raw):
        return True
    k_low = raw.lower()
    return any(tok in k_low for tok in _SENSITIVE_KEY_PARTS)


def _mask_diagnostic_text(text: str) -> str:
    raw = str(text or "")
    masked = scrub_sensitive_text(raw, max_len=max(len(raw) * 2, 4096))
    return masked + ("\n" if raw.endswith("\n") else "")


def _mask_diagnostic_chunk_fast(text: str) -> str:
    """Use the same rules for historical logs and live records, including multi-line values."""
    return _mask_diagnostic_text(text)


class _MaskingFormatter(logging.Formatter):
    """写入诊断文件前自动脱敏 Cookie / Token / API Key，防止凭据落入诊断包。"""

    def format(self, record: logging.LogRecord) -> str:
        raw = super().format(record)
        return _mask_diagnostic_text(raw)


def resolve_logs_dir() -> Path:
    base = Path(str(settings.resolved_app_data_dir or ".")).resolve()
    return base / "logs"


def _resolve_diagnostic_log_filename() -> str:
    """按进程角色分文件落盘：兼容旧播放进程独立写 diagnostic_playback.log，杜绝双进程争抢轮转损坏。"""
    from app.services.playback_sync import get_app_role

    if get_app_role() == "playback":
        return DIAGNOSTIC_PLAYBACK_LOG_FILENAME
    return DIAGNOSTIC_LOG_FILENAME


def _is_diagnostic_log_name(name: str) -> bool:
    s = str(name or "")
    return s.startswith(DIAGNOSTIC_LOG_FILENAME) or s.startswith(DIAGNOSTIC_PLAYBACK_LOG_FILENAME)


def _is_safe_log_file(path: Path, logs_dir: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        resolved = path.resolve()
        resolved.relative_to(logs_dir.resolve())
    except (OSError, ValueError) as exc:
        logger.debug("diagnostics unsafe log path skipped path=%s: %s", path, exc)
        return False
    name = path.name.lower()
    return name.endswith(".log") or ".log." in name


def _list_log_sources(logs_dir: Path) -> list[dict[str, Any]]:
    if not logs_dir.exists() or not logs_dir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    try:
        children = sorted(logs_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        logger.debug("diagnostics list logs_dir failed: %s", exc)
        return []
    for p in children:
        if not _is_safe_log_file(p, logs_dir):
            continue
        try:
            st = p.stat()
            size = int(st.st_size)
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except OSError as exc:
            logger.debug("diagnostics stat log file skipped path=%s: %s", p, exc)
            continue
        entries.append(
            {
                "name": p.name,
                "rel_path": f"logs/{p.name}",
                "size_bytes": size,
                "updated_at": mtime,
                "is_diagnostic": _is_diagnostic_log_name(p.name),
            }
        )
    return entries


def _base_level_int() -> int:
    return getattr(logging, _DEFAULT_LEVEL_NAME, logging.INFO)


def _apply_runtime_diagnostic_mode(enabled: bool) -> None:
    """动态切换进程内诊断日志镜像与 DEBUG 级别，保持控制台 handler 级别不变避免刷屏。"""
    global _ACTIVE_HANDLER, _DIAGNOSTIC_ENABLED

    with _LOCK:
        base_lvl = _base_level_int()
        # 先移除旧 handler
        if _ACTIVE_HANDLER is not None:
            for lname in _MANAGED_LOGGER_NAMES:
                lg = logging.getLogger(lname)
                if _ACTIVE_HANDLER in lg.handlers:
                    lg.removeHandler(_ACTIVE_HANDLER)
            try:
                _ACTIVE_HANDLER.close()
            except OSError as exc:
                logger.debug("diagnostics close old handler skipped: %s", exc)
            _ACTIVE_HANDLER = None

        if enabled:
            logs_dir = resolve_logs_dir()
            logs_dir.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
            log_file = logs_dir / _resolve_diagnostic_log_filename()
            handler = RotatingFileHandler(
                filename=str(log_file),
                maxBytes=MAX_FILE_BYTES,
                backupCount=BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setLevel(logging.DEBUG)
            handler.setFormatter(
                _MaskingFormatter(
                    fmt="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            for lname in _MANAGED_LOGGER_NAMES:
                lg = logging.getLogger(lname)
                # 锁定已有控制台 StreamHandler 在 INFO（或 base_lvl），避免 DEBUG 刷爆 Docker 终端
                for existing in lg.handlers:
                    if isinstance(existing, logging.StreamHandler) and not isinstance(existing, logging.FileHandler):
                        existing.setLevel(max(existing.level or base_lvl, base_lvl))
                lg.setLevel(logging.DEBUG)
                # 仅对 root（""）或显式关闭 propagate 的子 logger 挂接 handler，杜绝日志双写
                if lname == "" or not lg.propagate:
                    lg.addHandler(handler)
            _ACTIVE_HANDLER = handler
            _DIAGNOSTIC_ENABLED = True
        else:
            for lname in _MANAGED_LOGGER_NAMES:
                lg = logging.getLogger(lname)
                lg.setLevel(base_lvl)
            _DIAGNOSTIC_ENABLED = False


def _read_persisted_enabled(db: Session) -> bool:
    parsed = read_config_raw(db, DIAGNOSTIC_CONFIG_KEY)
    return bool(parsed.get("enabled")) if isinstance(parsed, dict) else False


def _write_persisted_enabled(db: Session, enabled: bool) -> None:
    write_config_raw(
        db,
        DIAGNOSTIC_CONFIG_KEY,
        {
            "enabled": bool(enabled),
            "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
        commit=False,
    )


def restore_diagnostic_mode_on_startup(db: Session) -> bool:
    """进程启动时从 SystemConfig 自动恢复上次持久化的诊断模式开关。"""
    enabled = _read_persisted_enabled(db)
    if enabled:
        _apply_runtime_diagnostic_mode(True)
        logger.info("诊断模式已按持久化配置自动恢复（DEBUG -> %s）", resolve_logs_dir() / _resolve_diagnostic_log_filename())
    return enabled


def apply_playback_diagnostic_sync(*, enabled: bool | None = None, clear_logs: bool = False) -> dict[str, Any]:
    """供旧播放进程兼容接口 热同步/清理自身 diagnostic_playback.log，不重启 :8097 也不清直链缓存。"""
    deleted_files = 0
    freed_bytes = 0
    if clear_logs:
        logs_dir = resolve_logs_dir()
        was_enabled = bool(_DIAGNOSTIC_ENABLED)
        if was_enabled:
            _apply_runtime_diagnostic_mode(False)
        if logs_dir.exists() and logs_dir.is_dir():
            for p in list(logs_dir.iterdir()):
                if not _is_safe_log_file(p, logs_dir):
                    continue
                if not p.name.startswith(DIAGNOSTIC_PLAYBACK_LOG_FILENAME):
                    continue
                try:
                    sz = int(p.stat().st_size)
                    p.unlink()
                    deleted_files += 1
                    freed_bytes += sz
                except OSError as exc:
                    logger.warning("diagnostics remove playback log failed path=%s: %s", p, exc)
        target_enabled = bool(enabled) if enabled is not None else was_enabled
        if target_enabled:
            _apply_runtime_diagnostic_mode(True)
        return {
            "ok": True,
            "enabled": bool(_DIAGNOSTIC_ENABLED),
            "deleted_files": deleted_files,
            "freed_bytes": freed_bytes,
        }
    if enabled is not None:
        target_enabled = bool(enabled)
        if target_enabled != bool(_DIAGNOSTIC_ENABLED):
            _apply_runtime_diagnostic_mode(target_enabled)
            logger.info("播放面诊断模式已同步为 enabled=%s", target_enabled)
    return {
        "ok": True,
        "enabled": bool(_DIAGNOSTIC_ENABLED),
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
    }


def get_diagnostic_status(
    db: Session | None = None,
    *,
    persisted_override: bool | None = None,
    active_overrides_override: dict[str, dict[str, Any]] | None = None,
    strm_v2_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.core.exception_handlers import count_unhandled_5xx_24h
    from app.services.drive_protocol_overrides import snapshot_with_staleness
    from app.services.lsdir_engine.profiles import snapshot_active_protocol_overrides

    from app.services.strm_v2.publisher import get_strm_v2_diagnostics
    if persisted_override is not None:
        strm_v2 = strm_v2_override or get_strm_v2_diagnostics(db)
        persisted = bool(persisted_override)
        active_overrides = (
            dict(active_overrides_override)
            if active_overrides_override is not None
            else snapshot_active_protocol_overrides(None)
        )
    elif db is not None:
        persisted = _read_persisted_enabled(db)
        strm_v2 = get_strm_v2_diagnostics(db)
        active_overrides = snapshot_active_protocol_overrides(db)
    else:
        from app.db.session import session_scope

        with session_scope(auto_commit=False) as short_db:
            persisted = _read_persisted_enabled(short_db)
            strm_v2 = get_strm_v2_diagnostics(short_db)
            active_overrides = snapshot_active_protocol_overrides(short_db)
    active_overrides = snapshot_with_staleness(active_overrides)
    # 若持久化为开启但运行态尚未挂接（例如单元测试或热重载），自动对齐
    if persisted and not _DIAGNOSTIC_ENABLED:
        _apply_runtime_diagnostic_mode(True)
    logs_dir = resolve_logs_dir()
    sources = _list_log_sources(logs_dir)
    diag_files = [s for s in sources if s["is_diagnostic"]]
    total_diag_bytes = sum(int(s["size_bytes"]) for s in diag_files)
    total_all_bytes = sum(int(s["size_bytes"]) for s in sources)
    dl2_playback = _snapshot_dl2_playback_safe()
    edge_snap = _snapshot_edge_gateway_safe(dl2_playback)
    return _sanitize_obj({
        "enabled": bool(_DIAGNOSTIC_ENABLED),
        "current_level": "DEBUG" if _DIAGNOSTIC_ENABLED else _DEFAULT_LEVEL_NAME,
        "restore_level": _DEFAULT_LEVEL_NAME,
        "logs_dir": str(logs_dir),
        "collected_bytes": total_diag_bytes,
        "collected_files": len(diag_files),
        "total_log_bytes": total_all_bytes,
        "single_file_cap_bytes": MAX_FILE_BYTES,
        "backup_count": BACKUP_COUNT,
        "disk_cap_bytes": DISK_CAP_BYTES,
        "bundle_logs_cap_bytes": BUNDLE_LOGS_CAP_BYTES,
        "log_sources": sources,
        "active_writes": snapshot_active_writes(),
        "cache_freshness": snapshot_coordinator_stats(),
        "post_ingest": post_ingest_pipeline.get_stats(),
        "background_jobs": background_job_manager.stats(),
        "outbound_probes": outbound_probe_coordinator.stats(),
        "static_library_probe": _snapshot_static_probe_safe(),
        "drive_runtime": _snapshot_drive_runtime_safe(),
        "active_overrides": active_overrides,
        "strm_v2": strm_v2,
        "edge_gateway": edge_snap,
        "dl2_playback": dl2_playback,
        "dataplane": (dl2_playback.get("dataplane") if isinstance(dl2_playback, dict) else {}) or {},
        "multi_account_offload": _snapshot_multi_account_offload_safe(db),
        "unhandled_5xx_24h": count_unhandled_5xx_24h(),
    })


def _snapshot_dl2_playback_safe() -> dict[str, Any]:
    from app.services.playback_sync import fetch_playback_stats_snapshot

    return fetch_playback_stats_snapshot(timeout=1.5)


def _snapshot_edge_gateway_safe(dl2_playback: Any) -> dict[str, Any]:
    from app.services import core_client

    remote_edge = dl2_playback.get("edge_gateway") if isinstance(dl2_playback, dict) else None
    merge_remote = isinstance(dl2_playback, dict) and dl2_playback.get("source") == "playback_process"
    return core_client.snapshot_edge_gateway_telemetry_safe(remote_edge, merge_remote=merge_remote)


def _snapshot_drive_runtime_safe() -> dict[str, Any]:
    from app.extensions.runtime.drive_op import account_health_gatekeeper, playback_probe_shield
    from app.services.dl302_strm_parts.sidecar_mirror import get_sidecar_mirror_status
    from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon
    from app.services.monitor_organize.internal_hook import get_internal_hook_stats
    from app.services.monitor_organize.local_watcher import local_monitor_watch_manager
    from app.services.playback_sync import get_app_role, is_dual_process_enabled

    return {
        "app_role": get_app_role(),
        "dual_process_playback": is_dual_process_enabled(),
        "account_health": account_health_gatekeeper.snapshot(),
        "protocol_drift": account_health_gatekeeper.snapshot_protocol_drift(),
        "probe_shield": playback_probe_shield.stats(),
        "life_115_realtime": life_115_realtime_daemon.status(),
        "local_watcher": local_monitor_watch_manager.status(),
        "internal_hook": get_internal_hook_stats(),
        "sidecar_mirror": get_sidecar_mirror_status(),
    }


def _snapshot_static_probe_safe() -> dict[str, Any]:
    from app.services.static_library_probe import snapshot_static_library_probe_runtime

    return snapshot_static_library_probe_runtime()


def _snapshot_multi_account_offload_safe(db: Session | None) -> dict[str, Any]:
    """v3.1.0: 经 core_client 聚合主/子号分流拓扑与 JIT/分享池脱敏指标（开源壳零直接导入 Core）。"""
    from app.services import core_client

    try:
        if db is not None:
            return core_client.get_multi_account_topology_stats(db)
        from app.db.session import session_scope

        with session_scope(auto_commit=False) as short_db:
            return core_client.get_multi_account_topology_stats(short_db)
    except Exception as exc:
        logger.debug("snapshot multi_account_offload skipped: %s", exc)
        return {"available": False, "state": "error", "master_count": 0, "sub_player_count": 0, "total_active_replicas": 0, "total_replica_bytes": 0, "pools": [], "jit": {}, "share_pool": {}}


def set_diagnostic_mode(db: Session, *, enabled: bool) -> dict[str, Any]:
    from app.services.playback_sync import notify_playback_sync

    _write_persisted_enabled(db, bool(enabled))
    _apply_runtime_diagnostic_mode(bool(enabled))
    notify_playback_sync(diagnostic_mode=bool(enabled))
    logger.info("诊断模式已切换为 enabled=%s", bool(enabled))
    return get_diagnostic_status(db)


def clear_diagnostic_logs(db: Session) -> dict[str, Any]:
    """清理落盘目录中的诊断日志文件（不影响当前开启状态；开启中时会自动重建空文件）。"""
    logs_dir = resolve_logs_dir()
    was_enabled = bool(_DIAGNOSTIC_ENABLED)
    deleted_files = 0
    freed_bytes = 0

    if was_enabled:
        _apply_runtime_diagnostic_mode(False)

    if logs_dir.exists() and logs_dir.is_dir():
        for p in list(logs_dir.iterdir()):
            if not _is_safe_log_file(p, logs_dir):
                continue
            if not _is_diagnostic_log_name(p.name):
                continue
            try:
                sz = int(p.stat().st_size)
                p.unlink()
                deleted_files += 1
                freed_bytes += sz
            except OSError as exc:
                logger.warning("diagnostics remove log file failed path=%s: %s", p, exc)

    if was_enabled:
        _apply_runtime_diagnostic_mode(True)

    status = get_diagnostic_status(db)
    return {
        "ok": True,
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "status": status,
    }


def _sanitize_obj(obj: Any, key_hint: str = "", *, _path: tuple[str, ...] = ()) -> Any:
    # outbound_probes.domains / outbound_probes.sources 的键名为遥测域名/源名（如 "license" / "license_rules:*"），
    # 并非密钥字段；跳过键名整段遮蔽，内部字段与字符串仍按常规脱敏规则递归处理。
    in_probe_telemetry_map = (
        len(_path) == 2 and _path[0] == "outbound_probes" and _path[1] in {"domains", "sources"}
    )
    if not in_probe_telemetry_map and _is_sensitive_key(key_hint):
        # auth_failures、webhooks_sent 等指标保留类型，直接以凭据命名的数值仍须遮蔽。
        if isinstance(obj, (int, float, bool)) and key_hint.lower() in _NUMERIC_TELEMETRY:
            return obj
        return "***REDACTED***" if obj not in (None, "", [], {}) else ""
    if isinstance(obj, dict):
        next_path = (*_path, key_hint) if key_hint else _path
        return {str(k): _sanitize_obj(v, str(k), _path=next_path) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_obj(x, key_hint, _path=_path) for x in obj[:200]]
    if isinstance(obj, str):
        if is_encrypted(obj.strip()):
            return "***ENCRYPTED***"
        return _mask_diagnostic_text(obj)
    return obj


def _iso_utc(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(dt)


def _collect_system_info(db: Session) -> dict[str, Any]:
    conn = db.connection()
    dialect_name = str(getattr(getattr(conn, "dialect", None), "name", "unknown"))
    bundle_dl2_playback = _snapshot_dl2_playback_safe()
    bundle_edge_snap = _snapshot_edge_gateway_safe(bundle_dl2_playback)
    info = {
        "app_name": settings.app_name,
        "version": APP_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "database_dialect": dialect_name,
        "diagnostic_enabled": bool(_DIAGNOSTIC_ENABLED),
        "current_log_level": "DEBUG" if _DIAGNOSTIC_ENABLED else _DEFAULT_LEVEL_NAME,
        "logs_dir": str(resolve_logs_dir()),
        "active_writes": snapshot_active_writes(),
        "cache_freshness": snapshot_coordinator_stats(),
        "post_ingest": post_ingest_pipeline.get_stats(),
        "background_jobs": background_job_manager.stats(),
        "outbound_probes": outbound_probe_coordinator.stats(),
        "static_library_probe": _snapshot_static_probe_safe(),
        "drive_runtime": _snapshot_drive_runtime_safe(),
        "edge_gateway": bundle_edge_snap,
        "dl2_playback": bundle_dl2_playback,
    }
    return _sanitize_obj(info, "system_info")


def _collect_recent_failures(db: Session) -> dict[str, Any]:
    task_rows = (
        db.execute(
            select(TaskExecution)
            .where(TaskExecution.status.in_(("failed", "error", "partial")))
            .order_by(desc(TaskExecution.id))
            .limit(25)
        )
        .scalars()
        .all()
    )
    sync_rows = (
        db.execute(
            select(SyncExecution)
            .where(SyncExecution.status.in_(("failed", "error", "partial")))
            .order_by(desc(SyncExecution.id))
            .limit(25)
        )
        .scalars()
        .all()
    )
    op_rows = (
        db.execute(
            select(OperationLog)
            .where(OperationLog.status.in_(("failed", "error", "partial")))
            .order_by(desc(OperationLog.id))
            .limit(30)
        )
        .scalars()
        .all()
    )
    audit_rows = (
        db.execute(
            select(AuditLog)
            .where(AuditLog.success.is_(False))
            .order_by(desc(AuditLog.id))
            .limit(30)
        )
        .scalars()
        .all()
    )

    return _sanitize_obj({
        "failed_task_executions": [
            {
                "id": int(r.id),
                "task_id": int(r.task_id),
                "status": str(r.status or ""),
                "stage": str(getattr(r, "stage", "") or ""),
                "message": _mask_diagnostic_text(str(r.message or ""))[:500],
                "started_at": _iso_utc(r.started_at),
                "finished_at": _iso_utc(r.finished_at),
                "log_tail": _mask_diagnostic_text(str(getattr(r, "run_log", "") or ""))[-2000:],
            }
            for r in task_rows
        ],
        "failed_sync_executions": [
            {
                "id": int(r.id),
                "sync_task_id": int(r.sync_task_id),
                "status": str(r.status or ""),
                "message": _mask_diagnostic_text(str(r.message or ""))[:500],
                "started_at": _iso_utc(r.started_at),
                "finished_at": _iso_utc(r.finished_at),
            }
            for r in sync_rows
        ],
        "failed_operation_logs": [
            {
                "id": int(r.id),
                "module": str(r.module or ""),
                "action": str(r.action or ""),
                "status": str(r.status or ""),
                "target_name": _mask_diagnostic_text(str(r.target_name or ""))[:160],
                "summary": _mask_diagnostic_text(str(r.summary or ""))[:400],
                "error_message": _mask_diagnostic_text(str(r.error_message or ""))[:400],
                "started_at": _iso_utc(r.started_at),
            }
            for r in op_rows
        ],
        "failed_audit_logs": [
            {
                "id": int(r.id),
                "action": str(r.action or ""),
                "target_type": str(r.target_type or ""),
                "target_id": str(r.target_id or ""),
                "error_message": _mask_diagnostic_text(str(getattr(r, "error_message", "") or ""))[:400],
                "created_at": _iso_utc(getattr(r, "created_at", None)),
            }
            for r in audit_rows
        ],
    })


def _collect_sanitized_config_snapshot(db: Session) -> dict[str, Any]:
    # P2-2 (M-25): 原始 SQL 列直读 system_configs，绕过 ORM EncryptedText 钩子提前置空，真实识别坏密文
    cfg_rows = db.execute(
        text("SELECT config_key, config_json FROM system_configs ORDER BY config_key ASC")
    ).all()
    configs: dict[str, Any] = {}
    for raw_key, raw_obj in cfg_rows:
        key = str(raw_key or "")
        if _is_sensitive_key(key):
            configs[key] = "***REDACTED***"
            continue
        if isinstance(raw_obj, UndecryptableSentinel):
            configs[key] = "***UNDECRYPTABLE***"
            continue
        raw_val = str(raw_obj or "")
        stripped_val = raw_val.strip()
        if is_encrypted(stripped_val):
            cipher_state = verify_encrypted_secret(stripped_val)
            if cipher_state == "corrupted":
                configs[key] = "***UNDECRYPTABLE***"
                continue
            try:
                decrypted_val = decrypt_secret(stripped_val)
            except Exception as exc:
                logger.warning("诊断配置解密失败 key=%s err=%s", key, exc)
                configs[key] = "***UNDECRYPTABLE***"
                continue
            try:
                parsed = json.loads(decrypted_val)
                configs[key] = _sanitize_obj(parsed, key)
            except (ValueError, TypeError):
                configs[key] = "***ENCRYPTED***"
            continue
        try:
            parsed = json.loads(raw_val)
            configs[key] = _sanitize_obj(parsed, key)
        except (ValueError, TypeError):
            configs[key] = _mask_diagnostic_text(raw_val)[:500]

    acc_rows = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
    accounts = [
        {
            "id": int(a.id),
            "name": str(a.name or ""),
            "drive_type": str(a.drive_type or ""),
            "enabled": bool(a.enabled),
            "is_default": bool(getattr(a, "is_default", False)),
            "runtime_status": str(getattr(a, "runtime_status", "") or ""),
            "last_error": _mask_diagnostic_text(str(getattr(a, "last_error", "") or ""))[:300],
        }
        for a in acc_rows
    ]
    return {
        "system_configs": configs,
        "drive_accounts": _sanitize_obj(accounts),
    }


def cleanup_temp_bundle_file(path: Path | str | None) -> None:
    """安全删除诊断包临时文件（供 FastAPI BackgroundTask 回调清理）。"""
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("diagnostics cleanup temp bundle failed path=%s: %s", path, exc)


def _stream_masked_log_into_zip(
    zf: zipfile.ZipFile,
    fpath: Path,
    arcname: str,
    max_bytes: int,
) -> tuple[int, bool]:
    """分块流式脱敏写入日志至 ZIP，避免整文件读入内存触发高水位峰值。"""
    file_size = int(fpath.stat().st_size)
    truncated = file_size > max_bytes
    to_read = min(file_size, max_bytes)
    trimmed_head_bytes = 0
    written_raw = 0
    with fpath.open("rb") as src_fp, zf.open(arcname, "w") as dst_fp:
        if truncated:
            src_fp.seek(file_size - max_bytes)
            # Phase 4-3 (E-02): Drop partial first line after mid-file seek so a cut right after `token=` never leaks raw tail!
            while to_read:
                fragment = src_fp.readline(min(to_read, _STREAM_CHUNK_BYTES))
                if not fragment:
                    break
                trimmed_head_bytes += len(fragment)
                to_read -= len(fragment)
                if fragment.endswith(b"\n"):
                    break
        # A pretty-printed credential may span lines. Split at record starts, not
        # arbitrary newlines. Discard any unknown continuation after a tail seek.
        carry = b""
        discard = truncated
        while written_raw < to_read:
            chunk = src_fp.read(min(_STREAM_CHUNK_BYTES, to_read - written_raw))
            if not chunk:
                break
            written_raw += len(chunk)
            chunk = carry + chunk
            if discard:
                first = _LOG_RECORD_START.search(chunk)
                if not first:
                    carry = chunk[chunk.rfind(b"\n") + 1:]
                    if len(carry) > 32:
                        carry = b"?"  # a partial long line cannot be a record start
                    continue
                chunk = chunk[first.start():]
                discard = False
            last = 0
            for match in _LOG_RECORD_START.finditer(chunk):
                last = match.start()
            if last:
                text = chunk[:last].decode("utf-8", errors="replace")
                dst_fp.write(_mask_diagnostic_chunk_fast(text).encode("utf-8"))
            carry = chunk[last:]
            if len(carry) > _MAX_LOG_RECORD_BYTES:
                dst_fp.write(b"[oversized log record omitted]\n")
                carry, discard = b"?", True
        if carry and not discard:
            dst_fp.write(_mask_diagnostic_chunk_fast(carry.decode("utf-8", errors="replace")).encode("utf-8"))
    return written_raw + trimmed_head_bytes, truncated


def build_diagnostic_bundle_file(
    db: Session,
    *,
    lock_timeout_s: float | None = None,
    max_log_bytes: int | None = None,
) -> tuple[Path, str, int]:
    """一键极速流式打包脱敏诊断包至临时文件（默认取最新 12 MiB 日志 + level-1 压缩防反代 504，返回 `(tmp_path, filename, size_bytes)`）。"""
    timeout = _BUNDLE_LOCK_TIMEOUT_S if lock_timeout_s is None else max(0.0, float(lock_timeout_s))
    if not _BUNDLE_LOCK.acquire(timeout=timeout):
        raise conflict("DIAGNOSTIC_BUNDLE_BUSY", "正在打包另一份诊断包，请稍后重试")

    try:
        # 若正在采集日志，先 flush 保证最新日志进入压缩包
        with _LOCK:
            if _ACTIVE_HANDLER is not None:
                try:
                    _ACTIVE_HANDLER.flush()
                except OSError as exc:
                    logger.debug("diagnostics flush active handler skipped: %s", exc)

        # 先集中完成 3 份轻量 DB 快照，再进入文件流式压缩，避免打包期间长占 DB 读事务
        system_info_json = json.dumps(_collect_system_info(db), ensure_ascii=False, indent=2)
        recent_failures_json = json.dumps(_collect_recent_failures(db), ensure_ascii=False, indent=2)
        config_snapshot_json = json.dumps(_collect_sanitized_config_snapshot(db), ensure_ascii=False, indent=2)

        now_tag = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        filename = f"cloudautostrm-diagnostic-{now_tag}.zip"

        fd, tmp_name = tempfile.mkstemp(prefix="cloudautostrm-diag-", suffix=".zip")  # media-fs-perm: allowed-private-data
        os.close(fd)
        tmp_path = Path(tmp_name)

        eff_cap = DEFAULT_BUNDLE_LOGS_CAP_BYTES if max_log_bytes is None else max(0, min(int(max_log_bytes), BUNDLE_LOGS_CAP_BYTES))

        try:
            with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                zf.writestr("system_info.json", system_info_json)
                zf.writestr("recent_failures.json", recent_failures_json)
                zf.writestr("config_snapshot.json", config_snapshot_json)

                logs_dir = resolve_logs_dir()
                sources = _list_log_sources(logs_dir)
                remaining = eff_cap
                included_manifest: list[dict[str, Any]] = []
                for src in sources:
                    if remaining <= 0:
                        break
                    fpath = logs_dir / src["name"]
                    if not _is_safe_log_file(fpath, logs_dir):
                        continue
                    try:
                        used_bytes, truncated = _stream_masked_log_into_zip(
                            zf,
                            fpath,
                            src["rel_path"],
                            remaining,
                        )
                    except OSError as exc:
                        logger.warning("diagnostics read log file failed path=%s: %s", fpath, exc)
                        continue
                    remaining -= used_bytes
                    included_manifest.append(
                        {
                            "rel_path": src["rel_path"],
                            "bytes": used_bytes,
                            "truncated": truncated,
                        }
                    )
                zf.writestr(
                    "logs_manifest.json",
                    json.dumps(
                        {
                            "logs_cap_bytes": eff_cap,
                            "total_source_bytes": sum(int(s.get("size_bytes") or 0) for s in sources),
                            "files": included_manifest,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
            size_bytes = int(tmp_path.stat().st_size)
            return tmp_path, filename, size_bytes
        except Exception:
            cleanup_temp_bundle_file(tmp_path)
            raise
    finally:
        _BUNDLE_LOCK.release()


def build_diagnostic_bundle_zip(db: Session) -> tuple[bytes, str]:
    """一键打包脱敏诊断包 ZIP（兼容返回 `(zip_bytes, filename)`，底层复用流式临时文件）。"""
    tmp_path, filename, _ = build_diagnostic_bundle_file(db)
    try:
        return tmp_path.read_bytes(), filename
    finally:
        cleanup_temp_bundle_file(tmp_path)
