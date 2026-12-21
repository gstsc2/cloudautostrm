"""Full-database generational restore execution helper (Phase 4-3 C-01/C-02)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import secrets as _sec_mod
import shutil
import sqlite3
import tempfile
import threading
from typing import Any

from app.core.net_safety import is_path_within
from app.core.settings import reload_secrets_into_settings, secrets_file_lock, settings, write_secrets_atomic
from app.services import core_client, operation_logs
from app.services.backup_restore_parts.generational_state import (
    PHASE_SWITCHED_AWAITING_READY,
    apply_monotonic_security_guards_sqlite,
    attempt_rollback_to_previous_generation,
    begin_generation_switch,
    capture_live_security_floor,
    commit_generation_pointer,
    complete_generation_readiness,
    get_restore_generation_state,
    merge_monotonic_license_payloads,
    parse_and_validate_secrets_bytes,
    restore_mysql_logical_snapshot,
    rollback_mysql_logical_snapshot,
    suppress_generation_first_write_hook,
    validate_logical_snapshot_decryptability,
    validate_staged_sqlite_decryptability,
    verify_live_engine_decryptability,
)

from .restore_schema import prepare_sqlite_snapshot, read_generation, rotate_restored_identity, verify_restored_database

logger = logging.getLogger(__name__)
_BACKUP_RESTORE_MUTEX = threading.Lock()
_pending_scheduler: tuple[str, Any] | None = None


def _prevalidate_license_payloads(verified_payloads: dict[str, bytes]) -> None:
    from app.services import license_runtime

    files = {name: verified_payloads[name] for name in license_runtime.LICENSE_FILES if name in verified_payloads}
    if not files:
        return
    if any(not 0 < len(raw) <= 16384 for raw in files.values()):
        raise ValueError("备份包授权文件大小无效，已中止恢复")
    if "license_device_key.json" in files:
        license_runtime._private(json.loads(files["license_device_key.json"]))


def _generations_backup_root() -> Path:
    root = Path(settings.resolved_app_data_dir) / "generations"
    root.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    return root


def _swap_cas_store_assets(
    *,
    has_cas_store_snapshot: bool,
    cas_stage_dir: Path | None,
    has_dl302_snapshot: bool,
    cas_target: Path,
    prev_gen_dir: Path,
) -> tuple[list[str], Path | None]:
    """Swap CAS store without EVER deleting old-gen CAS during cutover (Boundary 2 preservation)."""
    restored: list[str] = []
    preserved_old_cas: Path | None = None
    if has_cas_store_snapshot and cas_stage_dir is not None and cas_stage_dir.exists():
        cas_target.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
        staging_cas = Path(tempfile.mkdtemp(prefix=".cas_store_restore_", dir=str(cas_target.parent)))
        backup_old_cas = prev_gen_dir / "cas_store"
        if backup_old_cas.exists():
            backup_old_cas = prev_gen_dir / f"cas_store_{_sec_mod.token_hex(4)}"
        moved_old = False
        try:
            shutil.copytree(cas_stage_dir, staging_cas, dirs_exist_ok=True)
            if cas_target.exists() or cas_target.is_symlink():
                backup_old_cas.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
                try:
                    os.replace(cas_target, backup_old_cas)
                except OSError:
                    shutil.move(str(cas_target), str(backup_old_cas))
                moved_old = True
                preserved_old_cas = backup_old_cas
            try:
                os.replace(staging_cas, cas_target)
            except Exception:
                if moved_old and backup_old_cas.exists() and not cas_target.exists():
                    try:
                        os.replace(backup_old_cas, cas_target)
                    except OSError:
                        shutil.move(str(backup_old_cas), str(cas_target))
                raise
        except Exception:
            if staging_cas.exists():
                shutil.rmtree(staging_cas, ignore_errors=True)
            raise
        # CRITICAL (dot §1.1 Boundary 2): NEVER rmtree(backup_old_cas) here!
        # Old-generation CAS MUST remain preserved until Boundary 3 (first write + Go ready).
        restored.append("cas_store")
    elif has_dl302_snapshot and cas_target.exists() and cas_target.is_dir():
        # Preserve stale CAS files in prev_gen_dir instead of permanently unlinking during cutover
        cas_target_resolved = cas_target.resolve()
        backup_old_cas = prev_gen_dir / "cas_store_stale"
        cleared_cnt = 0
        for old_cas in list(cas_target_resolved.rglob("*.cas")):
            try:
                resolved_old = old_cas.resolve()
                if is_path_within(resolved_old, cas_target_resolved, strict_child=True) and resolved_old.is_file():
                    rel = resolved_old.relative_to(cas_target_resolved)
                    dst = backup_old_cas / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
                    shutil.move(str(resolved_old), str(dst))
                    cleared_cnt += 1
            except OSError as clr_exc:
                logger.debug("archive stale cas manifest after restore skipped path=%s err=%s", old_cas, clr_exc)
        if cleared_cnt > 0:
            preserved_old_cas = backup_old_cas
            restored.append(f"cas_store_cleared({cleared_cnt})")
    return restored, preserved_old_cas


def _restore_physical_assets_before_commit(
    *,
    sqlite_target: Path | None,
    old_db_backup: Path | None,
    swapped_db: bool,
    bind_engine: Any = None,
    mysql_rollback_handle: dict[str, Any] | None = None,
    secrets_path: Path,
    old_secrets_bytes: bytes | None,
    swapped_secrets: bool,
    cas_target: Path,
    preserved_old_cas: Path | None,
    swapped_cas: bool,
    old_license_files: dict[str, bytes],
    swapped_license: bool,
) -> None:
    """Physically undo any partial live asset swap if an exception happens BEFORE pointer commit (Boundary 1)."""
    if swapped_db and sqlite_target is not None and old_db_backup is not None and old_db_backup.exists():
        try:
            src_c = sqlite3.connect(str(old_db_backup), timeout=30.0)
            dst_c = sqlite3.connect(str(sqlite_target), timeout=30.0)
            try:
                src_c.backup(dst_c)
            finally:
                dst_c.close()
                src_c.close()
        except Exception as exc:
            logger.error("Boundary-1 physical rollback of sqlite DB failed: %s", exc)
    elif swapped_db and mysql_rollback_handle is not None and bind_engine is not None:
        try:
            engine_obj = bind_engine.engine if hasattr(bind_engine, "engine") else bind_engine
            rollback_mysql_logical_snapshot(engine_obj, mysql_rollback_handle)
        except Exception as exc:
            logger.error("Boundary-1 physical rollback of MySQL/logical DB failed: %s", exc)
    if old_secrets_bytes is not None and (
        swapped_secrets or not secrets_path.exists() or secrets_path.read_bytes() != old_secrets_bytes
    ):
        try:
            old_sec_dict = json.loads(old_secrets_bytes.decode("utf-8"))
            if isinstance(old_sec_dict, dict):
                with secrets_file_lock(secrets_path):
                    write_secrets_atomic(secrets_path, old_sec_dict)
                reload_secrets_into_settings(secrets_path)
        except Exception as exc:
            logger.error("Boundary-1 physical rollback of secrets.json failed: %s", exc)
    if swapped_cas and preserved_old_cas is not None and preserved_old_cas.exists():
        try:
            if cas_target.exists():
                shutil.rmtree(cas_target, ignore_errors=True)
            try:
                os.replace(preserved_old_cas, cas_target)
            except OSError:
                shutil.move(str(preserved_old_cas), str(cas_target))
        except Exception as exc:
            logger.error("Boundary-1 physical rollback of cas_store failed: %s", exc)
    if swapped_license and old_license_files:
        try:
            from app.services import license_runtime

            license_runtime.restore_files(old_license_files)
        except Exception as exc:
            logger.error("Boundary-1 physical rollback of license files failed: %s", exc)


def _precheck_and_parse_full_restore(
    *,
    confirm: bool,
    manifest: dict[str, Any],
    sqlite_target: Path | None,
    has_db_snapshot: bool,
    sqlite_stream_path: Path | None,
    has_mysql_snapshot: bool,
    mysql_json_path: Path | None,
    can_restore_cas_assets: bool,
    db_summary: dict[str, Any] | None,
    has_dl302_snapshot: bool,
    dl302_summary: dict[str, Any] | None,
    secrets_bytes: bytes | None,
    verified_payloads: dict[str, bytes],
) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    if not confirm:
        raise ValueError("整库快照恢复属于高危覆盖操作，必须显式传入 confirm=true")
    if manifest.get("include_secrets") is not True:
        raise ValueError(
            "脱敏备份快照（include_secrets=false）严禁执行整库恢复（否则将清空用户密码与网盘凭据导致全员锁死）；"
            "请改用 mode=config_only 预览后按白名单导入"
        )
    if sqlite_target is not None:
        if not has_db_snapshot or sqlite_stream_path is None:
            if not can_restore_cas_assets:
                raise ValueError("该备份包不含 database.sqlite3 整库快照，无法执行整库恢复")
        elif not (db_summary or {}).get("integrity_ok"):
            raise ValueError(f"备份包内 SQLite 快照完整性校验未通过：{(db_summary or {}).get('integrity_message')}")
    elif not has_mysql_snapshot and not can_restore_cas_assets:
        raise ValueError("当前部署未使用本地 SQLite 文件数据库，且备份包不含 database.mysql.json / dl302 / cas_store 快照，无法执行整库恢复")
    if has_dl302_snapshot and not (dl302_summary or {}).get("integrity_ok"):
        raise ValueError(f"备份包内 dl302.sqlite3 快照完整性校验未通过：{(dl302_summary or {}).get('integrity_message')}")

    parsed_secrets: dict[str, str] | None = None
    if secrets_bytes is not None:
        parsed_secrets = parse_and_validate_secrets_bytes(secrets_bytes)
    elif has_db_snapshot or has_mysql_snapshot:
        parsed_secrets = {
            "jwt_secret_key": str(settings.jwt_secret_key or ""),
            "refresh_token_pepper": str(settings.refresh_token_pepper or ""),
            "internal_runtime_notify_token": str(settings.internal_runtime_notify_token or ""),
            "credential_encryption_key": str(settings.credential_encryption_key or ""),
            "strm_signing_key": str(settings.strm_signing_key or ""),
        }
    _prevalidate_license_payloads(verified_payloads)

    if has_db_snapshot and sqlite_stream_path is not None and parsed_secrets is not None:
        validate_staged_sqlite_decryptability(sqlite_stream_path, parsed_secrets)
    mysql_obj: dict[str, Any] | None = None
    if has_mysql_snapshot and mysql_json_path is not None:
        mysql_obj = json.loads(mysql_json_path.read_text(encoding="utf-8"))
        if parsed_secrets is not None:
            validate_logical_snapshot_decryptability(mysql_obj, parsed_secrets)
    return parsed_secrets, mysql_obj


def _evaluate_go_ack_ready(go_ack: dict[str, Any] | None, *, verify_license: bool = False) -> bool:
    """An acknowledged snapshot alone does not prove the hot license policy converged."""
    from app.services import playback_sync

    if not isinstance(go_ack, dict):
        return not playback_sync.has_active_dataplane_gateway()
    if go_ack.get("ok") is not True or go_ack.get("applied", True) is not True:
        return False
    external = core_client.get_core_mode() == "external"
    if not external and not (verify_license and playback_sync.has_active_dataplane_gateway()):
        return True
    if external and go_ack.get("applied", go_ack.get("reverse_proxy_reloaded")) is not True:
        return False

    try:
        from app.services import license_runtime

        if external and "license_policy" in go_ack:
            remote = go_ack["license_policy"]
        else:
            probe = playback_sync.probe_playback_process()
            data = probe.get("data") if probe.get("ok") is True else None
            remote = data.get("license_policy") if isinstance(data, dict) else None
        local = license_runtime.get_effective_policy_cached()
        fields = ("state", "tier", "degraded", "capabilities_mask", "max_concurrent_proxy_streams")
        if isinstance(remote, dict) and all(
            k in remote and type(remote[k]) is type(local[k]) and remote[k] == local[k] for k in fields
        ):
            return True
    except Exception as exc:
        logger.warning("恢复后授权策略探测失败 (%s)", type(exc).__name__)
        return False
    logger.warning("恢复后 Go 授权策略未确认或与本地不一致，保持未就绪")
    return False


def reverify_full_restore_readiness(pending: dict[str, Any], go_ack: dict[str, Any]) -> None:
    """A later external sync can finish the same cutover without restoring the DB again."""
    global _pending_scheduler
    if (pending.get("phase") != PHASE_SWITCHED_AWAITING_READY or pending.get("first_write_occurred")
            or not pending.get("active_generation") or not _BACKUP_RESTORE_MUTEX.acquire(blocking=False)):
        return  # The original restore owns the first readiness check.
    try:
        with suppress_generation_first_write_hook():
            if not _evaluate_go_ack_ready(go_ack, verify_license=True) or get_restore_generation_state() != pending:
                return
            from app.db.runtime import engine
            verify_restored_database(engine, pending.get("database_proof"))
            generation = pending["active_generation"]
            complete_generation_readiness(generation, python_ok=True, go_ok=True)
            if _pending_scheduler is not None and _pending_scheduler[0] == generation:
                _resume_scheduler_best_effort(_pending_scheduler[1], "restore_reverified")
                _pending_scheduler = None
    except Exception as exc:
        logger.warning("整库恢复就绪复核失败 (%s)", type(exc).__name__)
    finally:
        _BACKUP_RESTORE_MUTEX.release()


def _restore_primary_db_staged(
    *,
    db: Any,
    sqlite_target: Path | None,
    has_db_snapshot: bool,
    sqlite_stream_path: Path | None,
    has_mysql_snapshot: bool,
    mysql_obj: dict[str, Any] | None,
    parsed_secrets: dict[str, str] | None,
    secrets_bytes: bytes | None,
    security_floor: dict[str, Any],
    prev_gen_dir: Path,
) -> tuple[bool, bool, Path | None, dict[str, Any] | None, list[str], dict[str, Any], Any]:
    from app.services import backup_restore as br

    bind_engine = db.get_bind()
    restored_items: list[str] = []
    guard_summary: dict[str, Any] = {}
    old_db_backup: Path | None = None
    mysql_rollback_handle: dict[str, Any] | None = None
    swapped_db = False
    main_sqlite_restored = False

    if sqlite_target is not None and has_db_snapshot and sqlite_stream_path is not None:
        try:
            db.commit()
        except Exception:
            db.rollback()
        db.close()
        if hasattr(bind_engine, "dispose"):
            bind_engine.dispose()

        old_db_backup = prev_gen_dir / "app.db"
        live_snap_src = sqlite3.connect(str(sqlite_target), timeout=30.0)
        live_snap_dst = sqlite3.connect(str(old_db_backup), timeout=30.0)
        try:
            live_snap_src.backup(live_snap_dst)
        finally:
            live_snap_dst.close()
            live_snap_src.close()

        src_conn = sqlite3.connect(str(sqlite_stream_path), timeout=30.0)
        live_ro = sqlite3.connect(str(old_db_backup), timeout=30.0)
        try:
            br._advance_restored_credentials(src_conn, live_ro)
            if parsed_secrets is not None:
                guard_summary = apply_monotonic_security_guards_sqlite(src_conn, security_floor, parsed_secrets)
        finally:
            live_ro.close()
            src_conn.close()

        from app.services.sync_plugin_legacy_migration import (
            legacy_sync_migration_deferred,
            set_deferred_legacy_sync_migration,
        )
        defer = br._restored_sync_key_changed(secrets_bytes) and not legacy_sync_migration_deferred()
        if defer:
            set_deferred_legacy_sync_migration()
        src_conn = sqlite3.connect(str(sqlite_stream_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(sqlite_target), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            swapped_db = True
        except Exception:
            if defer:
                set_deferred_legacy_sync_migration(False)
            raise
        finally:
            dst_conn.close()
            src_conn.close()
        restored_items.append("database.sqlite3")
        main_sqlite_restored = True
    elif sqlite_target is None and has_mysql_snapshot and mysql_obj is not None and parsed_secrets is not None:
        try:
            db.commit()
        except Exception:
            db.rollback()
        db.close()
        mysql_res = restore_mysql_logical_snapshot(
            bind_engine.engine if hasattr(bind_engine, "engine") else bind_engine,
            mysql_obj,
            parsed_secrets,
            security_floor=security_floor,
        )
        swapped_db = True
        mysql_rollback_handle = mysql_res.get("rollback_handle")
        restored_items.append("database.mysql.json")
        guard_summary["mysql_restored_rows"] = mysql_res.get("total_rows", 0)
    return main_sqlite_restored, swapped_db, old_db_backup, mysql_rollback_handle, restored_items, guard_summary, bind_engine


def _write_full_restore_oplog(
    *,
    filename: str,
    go_ready: bool,
    target_gen_id: str,
    pre_backup_name: str,
    restored_items: list[str],
    db_summary: Any,
    dl302_summary: Any,
    cas_store_count: int,
    guard_summary: dict[str, Any],
    gen_state: dict[str, Any],
    preserved_old_cas: Path | None,
) -> None:
    operation_logs.write_operation_log(
        None,
        module="backup",
        action="snapshot_restore_full",
        status="success" if go_ready else "warning",
        target_type="backup",
        target_name=filename,
        summary=(
            f"已完成整库快照恢复 {filename}（恢复前已自动留存 {pre_backup_name}，内存密钥已同步重载）"
            if go_ready
            else f"整库恢复 {filename} 已切指针但 Go 数据面未确认安全快照，已保持外部写入停写等待就绪"
        ),
        detail={
            "filename": filename,
            "mode": "full_database",
            "generation_id": target_gen_id,
            "pre_backup": pre_backup_name,
            "restored": restored_items,
            "database_summary": db_summary,
            "dl302_summary": dl302_summary,
            "cas_store_files_count": cas_store_count,
            "monotonic_guards": guard_summary,
            "status_lights": gen_state.get("status_lights"),
            "go_synced": go_ready,
            "old_cas_preserved_dir": str(preserved_old_cas) if preserved_old_cas else None,
        },
    )


def _resume_scheduler_best_effort(paused_scheduler: Any, context_label: str) -> None:
    if paused_scheduler is None:
        return
    try:
        paused_scheduler.resume()
    except Exception as res_exc:
        logger.debug("resume scheduler (%s) skipped: %s", context_label, res_exc)


def _build_full_restore_response(
    *,
    filename: str,
    go_ready: bool,
    target_gen_id: str,
    pre_backup_name: str,
    restored_items: list[str],
    db_summary: Any,
    dl302_summary: Any,
    cas_store_count: int,
    gen_state: dict[str, Any],
    guard_summary: dict[str, Any],
    preserved_old_cas: Path | None,
    main_sqlite_restored: bool,
) -> dict[str, Any]:
    return {
        "ok": bool(go_ready),
        "go_synced": bool(go_ready),
        "dry_run": False,
        "mode": "full_database",
        "restore_mode": "full_database",
        "filename": filename,
        "generation_id": target_gen_id,
        "safety_backup": pre_backup_name,
        "pre_restore_backup": pre_backup_name,
        "restored": restored_items,
        "database_summary": db_summary,
        "dl302_summary": dl302_summary,
        "cas_store_files_count": cas_store_count,
        "status_lights": gen_state.get("status_lights"),
        "monotonic_guards": guard_summary,
        "old_cas_preserved_dir": str(preserved_old_cas) if preserved_old_cas else None,
        "_main_sqlite_restored": main_sqlite_restored,
        "restart_recommended": True,
        "message": (
            f"已完成整库快照恢复（{filename}），恢复前安全快照：{pre_backup_name}，建议冷启容器完成双面代际对齐"
            if go_ready
            else "整库恢复已切换代际但 Go 数据面尚未确认新安全快照（外部写入已保持锁定，旧代 CAS 已保留可安全回退）"
        ),
    }


def _restore_secrets_and_dl302_assets(
    *,
    secrets_bytes: bytes | None,
    parsed_secrets: dict[str, str] | None,
    secrets_path: Path,
    main_sqlite_restored: bool,
    bind_engine: Any,
    has_dl302_snapshot: bool,
    dl302_stream_path: Path | None,
    sqlite_target: Path | None,
    mysql_rollback_handle: dict[str, Any] | None = None,
) -> tuple[bool, list[str], int]:
    from app.services import backup_restore as br
    from app.services.cas_db_migration import restore_or_cleanup_legacy_dl302_db

    restored: list[str] = []
    swapped_secrets = False
    if secrets_bytes is not None and parsed_secrets is not None:
        if not parsed_secrets.get("strm_signing_key"):
            parsed_secrets["strm_signing_key"] = _sec_mod.token_urlsafe(48)
            parsed_secrets["strm_signing_key_prev"] = parsed_secrets["jwt_secret_key"]
        with secrets_file_lock(secrets_path):
            write_secrets_atomic(secrets_path, parsed_secrets)
        reload_secrets_into_settings(secrets_path)
        swapped_secrets = True
        restored.append("secrets.json")
    if main_sqlite_restored:
        br._migrate_restored_sync_plugins(bind_engine, secrets_bytes)
    dl302_bytes = (
        dl302_stream_path.read_bytes()
        if (has_dl302_snapshot and dl302_stream_path is not None and dl302_stream_path.exists())
        else None
    )
    if restore_or_cleanup_legacy_dl302_db(
        has_dl302_snapshot=has_dl302_snapshot,
        dl302_bytes=dl302_bytes,
        sqlite_target=sqlite_target,
    ):
        restored.append("dl302.sqlite3")
    if swapped_secrets and mysql_rollback_handle is not None and bind_engine is not None:
        live_eng = bind_engine.engine if hasattr(bind_engine, "engine") else bind_engine
        post_check = verify_live_engine_decryptability(live_eng)
        return swapped_secrets, restored, int(post_check.get("verified_encrypted_cells", 0))
    return swapped_secrets, restored, 0


def _pause_scheduler_for_restore() -> Any:
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        sched = getattr(task_scheduler_manager, "scheduler", None)
        if sched is not None and getattr(sched, "running", False):
            sched.pause()
            return sched
    except Exception as exc:
        logger.debug("pause scheduler before restore skipped: %s", exc)
    return None


def execute_full_database_restore(
    db, filename, confirm, sqlite_target, has_db_snapshot, sqlite_stream_path, can_restore_cas_assets,
    db_summary, has_dl302_snapshot, dl302_summary, dl302_stream_path, secrets_bytes, has_cas_store_snapshot,
    cas_stage_dir, cas_store_count, verified_payloads, manifest,
    *, has_mysql_snapshot: bool = False, mysql_json_path: Path | None = None,
) -> dict[str, Any]:
    global _pending_scheduler
    from app.services import backup_restore as br, license_runtime

    parsed_secrets, mysql_obj = _precheck_and_parse_full_restore(
        confirm=confirm,
        manifest=manifest,
        sqlite_target=sqlite_target,
        has_db_snapshot=has_db_snapshot,
        sqlite_stream_path=sqlite_stream_path,
        has_mysql_snapshot=has_mysql_snapshot,
        mysql_json_path=mysql_json_path,
        can_restore_cas_assets=can_restore_cas_assets,
        db_summary=db_summary,
        has_dl302_snapshot=has_dl302_snapshot,
        dl302_summary=dl302_summary,
        secrets_bytes=secrets_bytes,
        verified_payloads=verified_payloads,
    )

    with _BACKUP_RESTORE_MUTEX, suppress_generation_first_write_hook():
        paused_scheduler = _pause_scheduler_for_restore()
        security_floor = capture_live_security_floor(db)
        pre_backup = br.create_backup_snapshot(db, tag="pre-restore", include_secrets=True)
        prev_state = get_restore_generation_state()
        prev_gen_id = str(prev_state.get("active_generation") or "gen-initial")
        target_gen_id = str(manifest.get("generation_id") or f"gen-restore-{_sec_mod.token_hex(4)}")

        prev_gen_dir = _generations_backup_root() / f"{prev_gen_id}_{_sec_mod.token_hex(4)}"
        prev_gen_dir.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data

        secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"
        old_secrets_bytes = secrets_path.read_bytes() if secrets_path.exists() else None
        old_license_files = dict(security_floor.get("live_license_files") or {})
        cas_target = br._target_cas_store_dir()
        old_db_backup: Path | None = None

        # Pre-compute monotonic license payloads BEFORE touching live files
        effective_license_payloads = merge_monotonic_license_payloads(verified_payloads, security_floor)

        begin_generation_switch(
            anchor_backup=pre_backup["filename"],
            target_backup=filename,
            target_generation_id=target_gen_id,
        )

        restored_items: list[str] = []
        main_sqlite_restored = False
        guard_summary: dict[str, Any] = {}
        pointer_committed = False
        swapped_db = False
        swapped_secrets = False
        swapped_cas = False
        swapped_license = False
        preserved_old_cas: Path | None = None
        mysql_rollback_handle: dict[str, Any] | None = None
        bind_engine: Any = None
        gen_state: dict[str, Any] = {}
        go_ready = False
        try:
            previous = read_generation(db)
            proof = {"assets_only": True}
            if sqlite_target is not None and has_db_snapshot and sqlite_stream_path is not None:
                prepare_sqlite_snapshot(sqlite_stream_path)
            main_sqlite_restored, swapped_db, old_db_backup, mysql_rollback_handle, db_items, guard_summary, bind_engine = _restore_primary_db_staged(
                db=db, sqlite_target=sqlite_target,
                has_db_snapshot=has_db_snapshot,
                sqlite_stream_path=sqlite_stream_path,
                has_mysql_snapshot=has_mysql_snapshot,
                mysql_obj=mysql_obj,
                parsed_secrets=parsed_secrets,
                secrets_bytes=secrets_bytes,
                security_floor=security_floor,
                prev_gen_dir=prev_gen_dir,
            )
            restored_items.extend(db_items)

            swapped_secrets, sec_dl302_items, post_verified = _restore_secrets_and_dl302_assets(
                secrets_bytes=secrets_bytes,
                parsed_secrets=parsed_secrets,
                secrets_path=secrets_path,
                main_sqlite_restored=main_sqlite_restored,
                bind_engine=bind_engine,
                has_dl302_snapshot=has_dl302_snapshot,
                dl302_stream_path=dl302_stream_path,
                sqlite_target=sqlite_target,
                mysql_rollback_handle=mysql_rollback_handle,
            )
            restored_items.extend(sec_dl302_items)
            # SystemConfig uses the restored credential key. Rotate only after
            # reloading that key, while physical rollback is still possible.
            if swapped_db:
                proof = rotate_restored_identity(bind_engine, previous)
            if post_verified:
                guard_summary["post_restore_verified_encrypted_cells"] = post_verified

            cas_restored, preserved_old_cas = _swap_cas_store_assets(
                has_cas_store_snapshot=has_cas_store_snapshot,
                cas_stage_dir=cas_stage_dir,
                has_dl302_snapshot=has_dl302_snapshot,
                cas_target=cas_target,
                prev_gen_dir=prev_gen_dir,
            )
            if cas_restored:
                swapped_cas = True
                restored_items.extend(cas_restored)

            lic_restored = license_runtime.restore_files(effective_license_payloads)
            if lic_restored:
                swapped_license = True
                restored_items.extend(lic_restored)

            verify_restored_database(bind_engine, proof)
            commit_generation_pointer(
                target_gen_id, database_proof=proof,
                old_cas_backup_dir=str(preserved_old_cas) if preserved_old_cas else None,
            )
            pointer_committed = True
            br._run_full_database_restore_post_hooks()
            go_ack = core_client.push_runtime_snapshot_best_effort()
            go_ready = _evaluate_go_ack_ready(go_ack, verify_license=swapped_license)
            verify_restored_database(bind_engine, proof)
            gen_state = complete_generation_readiness(target_gen_id, python_ok=True, go_ok=go_ready)
        except BaseException:
            if not pointer_committed:
                _restore_physical_assets_before_commit(
                    sqlite_target=sqlite_target,
                    old_db_backup=old_db_backup,
                    swapped_db=swapped_db,
                    bind_engine=bind_engine,
                    mysql_rollback_handle=mysql_rollback_handle,
                    secrets_path=secrets_path,
                    old_secrets_bytes=old_secrets_bytes,
                    swapped_secrets=swapped_secrets,
                    cas_target=cas_target,
                    preserved_old_cas=preserved_old_cas,
                    swapped_cas=swapped_cas,
                    old_license_files=old_license_files,
                    swapped_license=swapped_license,
                )
            try:
                attempt_rollback_to_previous_generation(reason="restore_cutover_exception")
            except Exception as rb_exc:
                logger.warning("rollback state update after restore failure: %s", rb_exc)
            if not pointer_committed:
                _resume_scheduler_best_effort(paused_scheduler, "boundary1_rollback")
            raise
        else:
            _pending_scheduler = None if go_ready else (target_gen_id, paused_scheduler)
            if go_ready:
                _resume_scheduler_best_effort(paused_scheduler, "restore_ready")

        summary = dict(
            filename=filename, go_ready=go_ready, target_gen_id=target_gen_id,
            pre_backup_name=pre_backup["filename"], restored_items=restored_items,
            db_summary=db_summary, dl302_summary=dl302_summary, cas_store_count=cas_store_count,
            guard_summary=guard_summary, gen_state=gen_state, preserved_old_cas=preserved_old_cas,
        )
        _write_full_restore_oplog(**summary)

    return _build_full_restore_response(**summary, main_sqlite_restored=main_sqlite_restored)
