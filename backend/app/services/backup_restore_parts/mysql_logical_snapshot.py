"""MySQL 8.0 logical table snapshot export (with full scrubbing parity) & shadow-table restore (Phase 4-3 C-02)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
import secrets as _secrets
import time
from typing import Any

from cryptography.fernet import InvalidToken
from sqlalchemy import Column, MetaData, Table, Text, column as sa_column, inspect as sa_inspect, select as sa_select, text
from sqlalchemy import tuple_
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.crypto import ENC_PREFIX, EncryptedText, should_encrypt_drive_credentials

logger = logging.getLogger(__name__)


def _safe_temp_table_name(prefix: str, tag: str, tbl_name: str) -> str:
    candidate = f"{prefix}_{tag}_{tbl_name}"
    if len(candidate) <= 64:
        return candidate
    digest = hashlib.sha1(tbl_name.encode("utf-8")).hexdigest()[:8]
    keep = max(1, 64 - len(prefix) - len(tag) - len(digest) - 3)
    return f"{prefix}_{tag}_{tbl_name[:keep]}_{digest}"


def _raw_select_stmt(table: Any) -> Any:
    """Select all columns while bypassing `EncryptedText.process_result_value` to preserve raw ciphertexts."""
    select_cols = [
        sa_column(c.name, Text()).label(c.name) if isinstance(c.type, EncryptedText) else c
        for c in table.columns
    ]
    return sa_select(*select_cols).select_from(table)


def _build_raw_insert_table(tbl: Any, md: MetaData, target_name: str) -> Table:
    """Build a Core Table matching `tbl` whose `EncryptedText` columns bind raw ciphertext without `_get_fernet()`."""
    cols = [
        Column(c.name, Text() if isinstance(c.type, EncryptedText) else c.type, nullable=c.nullable)
        for c in tbl.columns
    ]
    return Table(target_name, md, *cols)


def _encrypted_column_names(tbl: Any) -> tuple[str, ...]:
    return tuple(c.name for c in tbl.columns if isinstance(c.type, EncryptedText))


def _ensure_encrypted_batch_cells(
    tbl: Any,
    batch: list[dict[str, Any]],
    secrets_dict: dict[str, str],
) -> list[dict[str, Any]]:
    """Ensure every non-empty `EncryptedText` cell is encrypted with the target backup's `secrets_dict` key."""
    from app.services.backup_restore_parts import generational_state as gs

    enc_cols = _encrypted_column_names(tbl)
    if not enc_cols or not batch:
        return batch
    for item in batch:
        for col_name in enc_cols:
            val = item.get(col_name)
            if val is None or val == "":
                continue
            sval = str(val)
            if not sval.startswith(ENC_PREFIX):
                item[col_name] = gs._encrypt_with_secrets_dict(sval, secrets_dict)
    return batch


def _all_encrypted_check_specs() -> list[tuple[str, tuple[str, ...]]]:
    """Combine explicit `_ENCRYPTED_CHECK_SPECS` with all non-ephemeral ORM `EncryptedText` tables."""
    from app.db.base import Base
    from app.services.backup_restore_parts import generational_state as gs

    merged: dict[str, list[str]] = {}
    for tbl, cols in gs._ENCRYPTED_CHECK_SPECS:
        merged[tbl] = list(cols)
    ephemeral_tables = {"drive_account_token_locks"}
    for table in Base.metadata.sorted_tables:
        if table.name in ephemeral_tables:
            continue
        enc_cols = _encrypted_column_names(table)
        if not enc_cols:
            continue
        cur = merged.setdefault(table.name, [])
        for col in enc_cols:
            if col not in cur:
                cur.append(col)
    return [(tbl, tuple(cols)) for tbl, cols in merged.items()]


def _encode_cell(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, datetime):
        return {"__t__": "dt", "v": val.isoformat()}
    if isinstance(val, date):
        return {"__t__": "d", "v": val.isoformat()}
    if isinstance(val, Decimal):
        return {"__t__": "dec", "v": str(val)}
    if isinstance(val, (bytes, bytearray)):
        import base64

        return {"__t__": "b64", "v": base64.b64encode(bytes(val)).decode("ascii")}
    return str(val)


def _decode_cell(val: Any) -> Any:
    if isinstance(val, dict) and "__t__" in val and "v" in val:
        tag = val["__t__"]
        raw = str(val["v"])
        if tag == "dt":
            return datetime.fromisoformat(raw)
        if tag == "d":
            return date.fromisoformat(raw)
        if tag == "dec":
            return Decimal(raw)
        if tag == "b64":
            import base64

            return base64.b64decode(raw.encode("ascii"))
    return val


def _paged_rows(conn, table, page_size=500):
    """Keyset pagination, including non-integer and composite primary keys."""
    keys = list(table.primary_key.columns)
    stmt = _raw_select_stmt(table).execution_options(yield_per=32)
    if not keys:
        # No reliable page boundary. Keep a single server-side cursor instead.
        with conn.execute(stmt) as result:
            yield from result
        return

    stmt = stmt.order_by(*keys).limit(page_size)
    page = stmt
    while True:
        count = 0
        with conn.execute(page) as result:
            for row in result:
                count += 1
                yield row
        if count < page_size:
            return
        last = tuple(row._mapping[c.name] for c in keys)
        predicate = keys[0] > last[0] if len(keys) == 1 else tuple_(*keys) > last
        page = stmt.where(predicate)


def _encoded_rows(conn, table, cols, include_secrets):
    from app.services import backup_restore as br
    from app.services.backup_restore_parts.scrub_sqlite import SCRUB_DELETE_TABLES, scrub_logical_snapshot_row

    from app.services.backup_restore_parts.scrub_sqlite import SLOT_CONTROL, SLOT_RUNTIME_TABLES
    if table.name in SLOT_RUNTIME_TABLES or (not include_secrets and table.name in SCRUB_DELETE_TABLES):
        return
    secret_keys = frozenset(br._BACKUP_SECRET_CONFIG_KEYS)
    for row in _paged_rows(conn, table):
        encoded = [_encode_cell(v) for v in row]
        if not include_secrets or table.name == SLOT_CONTROL:
            encoded = scrub_logical_snapshot_row(
                table.name, cols, encoded, backup_secret_config_keys=secret_keys,
                redact_nested_fn=br._redact_nested_secrets,
                redact_system_config_fn=br._redact_system_config_value,
            )
        if encoded is not None:
            yield encoded


def _snapshot(conn, include_secrets, consume):
    from app.db.base import Base

    existing = set(sa_inspect(conn).get_table_names())
    counts = {}
    for table in Base.metadata.sorted_tables:
        if table.name in existing:
            cols = [c.name for c in table.columns]
            rows = _encoded_rows(conn, table, cols, include_secrets)
            try:
                counts[table.name] = consume(table.name, cols, rows)
            finally:
                rows.close()
    version = ""
    if "alembic_version" in existing:
        version = conn.scalar(text("SELECT version_num FROM alembic_version LIMIT 1"))
    return {
        "format": "cloudautostrm-logical-db-v1",
        "dialect": conn.dialect.name,
        "alembic_version": str(version or ""),
        "include_secrets": bool(include_secrets),
        "table_counts": counts,
    }


def export_mysql_logical_snapshot(db: Session, *, include_secrets: bool = False) -> dict[str, Any]:
    """Compatibility API for callers explicitly requiring a Python mapping."""
    tables = {}

    def collect(name, cols, rows):
        tables[name] = {"columns": cols, "rows": list(rows)}
        return len(tables[name]["rows"])

    return dict(_snapshot(db.connection(), include_secrets, collect), tables=tables)


def write_mysql_logical_snapshot(db: Session, target, *, include_secrets: bool, max_bytes: int) -> None:
    """Emit v1 JSON incrementally. Finish the consistent read before ZIP compression."""
    remaining = max_bytes
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode

    def write(chunk):
        nonlocal remaining
        data = chunk.encode("utf-8")
        remaining -= len(data)
        if remaining < 0:
            raise ValueError("安全限制：database.mysql.json 体积超出恢复上限")
        target.write(data)

    first = True

    def emit(name, cols, rows):
        nonlocal first
        write(("" if first else ",") + encode(name) + ':{"columns":' + encode(cols) + ',"rows":[')
        first = False
        count = 0
        for row in rows:
            write(("" if not count else ",") + encode(row))
            count += 1
        write("]}")
        return count

    write('{"tables":{')
    with db.get_bind().engine.connect() as conn:
        if conn.dialect.name == "mysql":
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
            conn.exec_driver_sql("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        header = _snapshot(conn, include_secrets, emit)
    write("}," + encode(header)[1:])


def validate_logical_snapshot_decryptability(snapshot_obj: dict[str, Any], secrets_dict: dict[str, str]) -> dict[str, int]:
    """Bypass validation for MySQL logical snapshots: reject if signature is valid but any ciphertext fails decryption."""
    from app.services.backup_restore_parts import generational_state as gs

    fernet = gs._build_fernet_for_secrets_dict(secrets_dict)
    tables_dump = snapshot_obj.get("tables") or {}
    checked = 0
    for tbl, cols in _all_encrypted_check_specs():
        tdata = tables_dump.get(tbl)
        if not isinstance(tdata, dict):
            continue
        tcols = list(tdata.get("columns") or [])
        col_positions = [(c, tcols.index(c)) for c in cols if c in tcols]
        for row in tdata.get("rows") or []:
            for cname, idx in col_positions:
                if idx >= len(row):
                    continue
                val = row[idx]
                if not isinstance(val, str) or not val.startswith(ENC_PREFIX):
                    continue
                checked += 1
                try:
                    fernet.decrypt(val[len(ENC_PREFIX) :].encode("ascii"))
                except (InvalidToken, ValueError, UnicodeError) as exc:
                    raise ValueError(
                        f"旁路校验失败：MySQL 备份签名正确但凭据密文无法使用包内密钥解密（{tbl}.{cname}），已拒绝切换启动"
                    ) from exc
    return {"checked_encrypted_cells": checked}


def verify_live_engine_decryptability(target_engine: Engine) -> dict[str, int]:
    """Post-cutover verification: confirm EVERY encrypted cell in live engine decrypts with active runtime settings."""
    from app.core.crypto import _get_decrypt_fernet
    from app.db.base import Base

    fernet = _get_decrypt_fernet()
    tables_by_name = {t.name: t for t in Base.metadata.sorted_tables}
    checked = 0
    with target_engine.connect() as conn:
        existing = set(sa_inspect(conn).get_table_names())
        for tbl_name, cols in _all_encrypted_check_specs():
            if tbl_name not in existing or tbl_name not in tables_by_name:
                continue
            table = tables_by_name[tbl_name]
            valid_cols = [c for c in cols if c in table.c]
            if not valid_cols:
                continue
            stmt = sa_select(*[sa_column(c, Text()).label(c) for c in valid_cols]).select_from(table)
            for row in conn.execute(stmt).fetchall():
                for cname, val in zip(valid_cols, row):
                    if not isinstance(val, str) or not val.startswith(ENC_PREFIX):
                        continue
                    checked += 1
                    try:
                        fernet.decrypt(val[len(ENC_PREFIX) :].encode("ascii"))
                    except (InvalidToken, ValueError, UnicodeError) as exc:
                        raise ValueError(
                            f"切后解密抽检失败：恢复后的 {tbl_name}.{cname} 无法使用当前生效主密钥解密，已中止提交"
                        ) from exc
    return {"verified_encrypted_cells": checked}


def _transform_logical_batch_with_guards(
    tbl_name: str,
    batch: list[dict[str, Any]],
    floor: dict[str, Any] | None,
    secrets_dict: dict[str, str],
    new_tombstones: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    from app.services.backup_restore_parts import generational_state as gs

    from app.services.backup_restore_parts.scrub_sqlite import SLOT_CONTROL, SLOT_RUNTIME_TABLES, scrub_slot_control
    if tbl_name == SLOT_CONTROL:
        return [scrub_slot_control(item) for item in batch]
    if tbl_name in SLOT_RUNTIME_TABLES or tbl_name in {"drive_account_token_locks", "sync_task_locks", "monitor_organize_task_locks"}:
        return []

    abort_map = {
        "task_executions": ("status", "aborted_on_restore"),
        "sync_executions": ("status", "aborted_on_restore"),
        "workflow_runs": ("status", "aborted_on_restore"),
        "monitor_organize_runs": ("status", "cancelled"),
        "storage_mutation_envelopes": ("state", "aborted_on_restore"),
        "replica_operation_jobs": ("state", "aborted_on_restore"),
        "dl302_cas_tasks": ("status", "aborted_on_restore"),
        "dl302_cas_task_items": ("status", "aborted_on_restore"),
        "offline_download_tasks": ("status", "aborted_on_restore"),
        "offline_downloads": ("status", "aborted_on_restore"),
    }
    always_proxy_ids = {int(x) for x in ((floor or {}).get("always_proxy_account_ids") or [])}
    unknown_states = (floor or {}).get("unknown_refresh_states") or {}
    live_epochs = (floor or {}).get("account_epochs") or {}
    live_rt_map = (floor or {}).get("account_live_rt_hashes") or {}
    consumed_rt_set = set(str(x) for x in ((floor or {}).get("consumed_rt_hashes") or []))

    for item in batch:
        if tbl_name in abort_map:
            col, abort_val = abort_map[tbl_name]
            if str(item.get(col) or "").lower() in gs._IN_FLIGHT_STANDARD_STATUSES:
                item[col] = abort_val
        if tbl_name == "monitor_organize_runs" and item.get("stats_json"):
            new_stats, changed = gs._clear_monitor_organize_pending_post_actions(str(item["stats_json"]))
            if changed:
                item["stats_json"] = new_stats
        if tbl_name == "tasks" and item.get("extra_json"):
            new_extra, n_off = gs._abort_offline_tasks_json(str(item["extra_json"]))
            if n_off > 0:
                item["extra_json"] = new_extra
        if tbl_name == "routing_policy_revisions" and always_proxy_ids:
            import hashlib as _hashlib

            raw_pol = item.get("policy_json")
            if not raw_pol:
                raise ValueError("备份中的分流策略记录为空，无法保证始终走服务器中转单调护栏，已中止恢复")
            try:
                pol = json.loads(gs._decode_text_cell(raw_pol))
            except (TypeError, ValueError, UnicodeDecodeError) as pol_exc:
                raise ValueError("备份中的分流策略记录已损坏，无法保证始终走服务器中转单调护栏，已中止恢复") from pol_exc
            if not isinstance(pol, dict) or not isinstance(pol.get("account_topology"), list):
                raise ValueError("备份中的分流策略记录结构异常，无法保证始终走服务器中转单调护栏，已中止恢复")
            changed = False
            for node in pol["account_topology"]:
                if not isinstance(node, dict):
                    continue
                aid_n = gs._safe_positive_int(node.get("account_id"))
                if aid_n is not None and aid_n in always_proxy_ids:
                    if node.get("always_proxy") is not True:
                        node["always_proxy"] = True
                        changed = True
            if changed:
                body = json.dumps(pol, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                item["policy_json"] = body
                if "checksum" in item:
                    item["checksum"] = _hashlib.sha256(body.encode("utf-8")).hexdigest()
                if "applied_go_revision" in item:
                    item["applied_go_revision"] = 0
        if tbl_name == "drive_accounts" and floor:
            aid = int(item.get("id") or 0)
            dtype = str(item.get("drive_type") or "")
            raw_cfg = item.get("config_json")
            was_enc = isinstance(raw_cfg, str) and raw_cfg.startswith(ENC_PREFIX)
            parsed_cfg: dict[str, Any] = {}
            raw_cfg_str = gs._decode_text_cell(raw_cfg) if raw_cfg is not None else ""
            is_empty_cfg = not raw_cfg_str.strip()
            cfg_ok = is_empty_cfg
            was_enc = raw_cfg_str.startswith(ENC_PREFIX)
            if not is_empty_cfg:
                try:
                    plain_cfg = gs._decrypt_with_secrets_dict(raw_cfg_str, secrets_dict)
                    obj = json.loads(plain_cfg)
                    if isinstance(obj, dict):
                        parsed_cfg = obj
                        cfg_ok = True
                except Exception as cfg_exc:
                    logger.warning("parse logical drive_accounts.config_json failed aid=%s: %s", aid, cfg_exc)
                    parsed_cfg = {}
                    if aid in always_proxy_ids:
                        raise ValueError(
                            f"备份中始终走服务器中转账号 {aid} 的配置无法解密或已损坏，为防止安全降级已中止恢复"
                        ) from cfg_exc
            if aid in always_proxy_ids and not cfg_ok:
                raise ValueError(
                    f"备份中始终走服务器中转账号 {aid} 的配置格式异常，为防止安全降级已中止恢复"
                )
            if aid in always_proxy_ids and cfg_ok and parsed_cfg.get("always_proxy") is not True:
                parsed_cfg["always_proxy"] = True
                new_plain = json.dumps(parsed_cfg, ensure_ascii=False)
                should_enc = (
                    was_enc
                    or should_encrypt_drive_credentials(dtype)
                    or bool(str(secrets_dict.get("credential_encryption_key") or "").strip())
                )
                item["config_json"] = (
                    gs._encrypt_with_secrets_dict(new_plain, secrets_dict) if should_enc else new_plain
                )
            bak_rt_hash = gs._extract_single_use_rt_hash(dtype, parsed_cfg)
            live_rt_info = live_rt_map.get(aid) or live_rt_map.get(str(aid)) or {}
            live_rt_hash = str(live_rt_info.get("rt_hash") or "")
            is_consumed = bool(
                bak_rt_hash
                and (bak_rt_hash in consumed_rt_set or (live_rt_hash and live_rt_hash != bak_rt_hash))
            )
            if str(aid) in unknown_states or is_consumed:
                reason = (
                    "恢复的备份包含已消费/已旋转的旧刷新令牌，已强制设为待重新授权以防重放踢号"
                    if is_consumed
                    else "恢复前该账号存在未确认的单次令牌刷新记录，已设为待重新授权以防重放旧令牌"
                )
                item["runtime_status"] = "reauth_required"
                item["last_error"] = reason
                if bak_rt_hash:
                    new_tombstones[f"token_refresh_tombstone:{bak_rt_hash}"] = {
                        "state": "unknown_outcome",
                        "drive_type": dtype,
                        "token_hash": bak_rt_hash,
                        "reason": reason,
                        "updated_at": round(time.time(), 3),
                    }
            if aid in live_epochs:
                cur_ep = int(item.get("credential_epoch") or 0)
                item["credential_epoch"] = max(cur_ep, int(live_epochs[aid])) + 1
    return batch


def _merge_logical_system_configs_floor(
    sys_batch: list[dict[str, Any]],
    floor: dict[str, Any],
    new_tombstones: dict[str, dict[str, Any]],
    secrets_dict: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    from app.services.backup_restore_parts import generational_state as gs

    by_key: dict[str, dict[str, Any]] = {}
    max_id = 0
    for row in sys_batch:
        if row.get("id") is not None:
            max_id = max(max_id, int(row["id"]))
        ck = str(row.get("config_key") or "")
        if ck:
            by_key[ck] = row

    can_encrypt = bool(secrets_dict and str(secrets_dict.get("credential_encryption_key") or "").strip())

    def _upsert(k: str, plain_v: str) -> None:
        nonlocal max_id
        stored_v = (
            gs._encrypt_with_secrets_dict(plain_v, secrets_dict)
            if (can_encrypt and secrets_dict is not None and not str(plain_v).startswith(ENC_PREFIX))
            else plain_v
        )
        if k in by_key:
            by_key[k]["config_json"] = stored_v
        else:
            max_id += 1
            now_dt = datetime.now(timezone.utc)
            new_row = {
                "id": max_id,
                "config_key": k,
                "config_json": stored_v,
                "created_at": now_dt,
                "updated_at": now_dt,
            }
            by_key[k] = new_row
            sys_batch.append(new_row)

    if "offline_download_tasks" in by_key and by_key["offline_download_tasks"].get("config_json"):
        raw_off = gs._decode_text_cell(by_key["offline_download_tasks"]["config_json"])
        plain_off = gs._decrypt_with_secrets_dict(raw_off, secrets_dict) if secrets_dict else raw_off
        new_off, n_off = gs._abort_offline_tasks_json(plain_off)
        if n_off > 0 and new_off is not None:
            _upsert("offline_download_tasks", new_off)
    for lk, lv in (floor.get("live_license_rows") or {}).items():
        if "revok" in lk.lower() or "seat_epoch" in lk.lower() or "floor" in lk.lower():
            _upsert(lk, lv)
    for gk, gv in (floor.get("token_refresh_guard_rows") or {}).items():
        _upsert(gk, gv)
    for tk, tv in (floor.get("token_refresh_tombstone_rows") or {}).items():
        _upsert(tk, tv)
    for tk, tv_obj in new_tombstones.items():
        _upsert(tk, json.dumps(tv_obj, ensure_ascii=False))
    if floor.get("unknown_refresh_states"):
        _upsert("token_refresh_unknown_states", json.dumps(floor["unknown_refresh_states"], ensure_ascii=False))
    if floor.get("consumed_rt_hashes"):
        _upsert("token_refresh_consumed_rts", json.dumps(floor["consumed_rt_hashes"], ensure_ascii=False))
    if floor.get("rules_min_version"):
        live_ver = str(floor["rules_min_version"])
        rkey = str(floor.get("rules_state_key") or "community_rules_state")
        existing_obj: dict[str, Any] = {}
        if rkey in by_key and by_key[rkey].get("config_json"):
            try:
                raw_rc = gs._decode_text_cell(by_key[rkey]["config_json"])
                plain_rc = gs._decrypt_with_secrets_dict(raw_rc, secrets_dict) if secrets_dict else raw_rc
                parsed = json.loads(plain_rc)
                if isinstance(parsed, dict):
                    existing_obj = parsed
            except (TypeError, ValueError, InvalidToken, UnicodeDecodeError) as exc:
                logger.debug("parse logical community_rules_state skipped: %s", exc)
                existing_obj = {}
        existing_obj["max_accepted_version"] = gs._max_version_str(
            str(existing_obj.get("max_accepted_version") or ""), live_ver
        )
        if "active_version" in existing_obj:
            existing_obj["active_version"] = gs._max_version_str(
                str(existing_obj.get("active_version") or ""), live_ver
            )
        _upsert(rkey, json.dumps(existing_obj, ensure_ascii=False))
    return sys_batch


def _read_alembic_version(conn: Any, existing: set[str]) -> str | None:
    if "alembic_version" not in existing:
        return None
    row = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).first()
    return str(row[0] or "") if row else ""


def _write_alembic_version(conn: Any, existing: set[str], version_num: str | None) -> None:
    ver = str(version_num or "").strip()
    if not ver or "alembic_version" not in existing:
        return
    conn.execute(text("DELETE FROM alembic_version"))
    conn.execute(text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": ver})


def _capture_raw_tables_for_rollback(
    conn: Any,
    existing: set[str],
    sorted_tables: list[Any],
    target_table_names: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """Capture exact raw rows (including raw ciphertexts) before non-MySQL logical overwrite for Boundary-1 rollback."""
    captured: dict[str, list[dict[str, Any]]] = {}
    for tbl in sorted_tables:
        if tbl.name not in existing or tbl.name not in target_table_names:
            continue
        col_names = [c.name for c in tbl.columns]
        rows = conn.execute(_raw_select_stmt(tbl)).fetchall()
        captured[tbl.name] = [dict(zip(col_names, r)) for r in rows]
    return captured


def _reverse_mysql_rename(conn: Any, shadow_tag: str, swapped_tables: list[tuple[str, str, str]]) -> None:
    if not swapped_tables:
        return
    abort_pairs: list[tuple[str, str, str]] = [
        (orig, _safe_temp_table_name("_cas_ab", shadow_tag, orig), old)
        for orig, _sh, old in swapped_tables
    ]
    rename_parts = ", ".join(
        f"`{orig}` TO `{ab}`, `{old}` TO `{orig}`" for orig, ab, old in abort_pairs
    )
    conn.execute(text(f"RENAME TABLE {rename_parts}"))
    for _orig, ab, _old in abort_pairs:
        try:
            conn.execute(text(f"DROP TABLE IF EXISTS `{ab}`"))
        except Exception as drop_exc:
            logger.debug("cleanup aborted mysql table %s skipped: %s", ab, drop_exc)


def rollback_mysql_logical_snapshot(target_engine: Engine, rollback_handle: dict[str, Any] | None) -> bool:
    """Physically roll back a swapped MySQL or non-MySQL logical snapshot when Boundary-1 fails before pointer commit."""
    if not isinstance(rollback_handle, dict) or not rollback_handle:
        return False
    from app.db.base import Base

    dialect = str(rollback_handle.get("dialect") or "")
    prev_alembic = rollback_handle.get("prev_alembic_version")
    if dialect == "mysql":
        swapped = list(rollback_handle.get("swapped_tables") or [])
        shadow_tag = str(rollback_handle.get("shadow_tag") or "rb")
        if not swapped:
            return False
        with target_engine.begin() as conn:
            existing = set(sa_inspect(conn).get_table_names())
            conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            try:
                _reverse_mysql_rename(conn, shadow_tag, swapped)
                _write_alembic_version(conn, existing, prev_alembic)
            finally:
                conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        return True

    prev_tables = rollback_handle.get("prev_tables")
    if not isinstance(prev_tables, dict):
        return False
    sorted_tables = list(Base.metadata.sorted_tables)
    raw_md = MetaData()
    with target_engine.begin() as conn:
        existing = set(sa_inspect(conn).get_table_names())
        if dialect == "sqlite":
            conn.execute(text("PRAGMA foreign_keys=OFF"))
        try:
            for tbl in reversed(sorted_tables):
                if tbl.name in existing and tbl.name in prev_tables:
                    conn.execute(tbl.delete())
            for tbl in sorted_tables:
                if tbl.name not in existing or tbl.name not in prev_tables:
                    continue
                rows = prev_tables[tbl.name]
                if rows:
                    raw_tbl = _build_raw_insert_table(tbl, raw_md, tbl.name)
                    conn.execute(raw_tbl.insert(), rows)
            _write_alembic_version(conn, existing, prev_alembic)
        finally:
            if dialect == "sqlite":
                conn.execute(text("PRAGMA foreign_keys=ON"))
    return True


def restore_mysql_logical_snapshot(
    target_engine: Engine,
    snapshot_obj: dict[str, Any],
    secrets_dict: dict[str, str],
    *,
    security_floor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Restore a verified logical snapshot using shadow-table staging (MySQL) + full monotonic security guards."""
    from app.db.base import Base

    if snapshot_obj.get("format") != "cloudautostrm-logical-db-v1":
        raise ValueError("不支持的逻辑数据库备份格式")
    if snapshot_obj.get("include_secrets") is not True:
        raise ValueError("脱敏逻辑备份快照禁止执行整库恢复")

    dec_info = validate_logical_snapshot_decryptability(snapshot_obj, secrets_dict)
    tables_dump = snapshot_obj.get("tables") or {}
    sorted_tables = list(Base.metadata.sorted_tables)
    restored_counts: dict[str, int] = {}

    if security_floor:
        for gk in ("secrets_generation", "strm_signing_key_generation", "jwt_secret_key_generation"):
            live_val = int(security_floor.get(gk, 1) or 1)
            try:
                rest_val = int(float(secrets_dict.get(gk) or 1))
            except (TypeError, ValueError):
                rest_val = 1
            secrets_dict[gk] = str(max(live_val, rest_val))

    prepared_batches: dict[str, list[dict[str, Any]]] = {}
    new_tombstones: dict[str, dict[str, Any]] = {}
    for tbl in sorted_tables:
        if tbl.name not in tables_dump:
            continue
        tdata = tables_dump[tbl.name]
        tcols = list(tdata.get("columns") or [])
        valid_cols = [c for c in tcols if c in tbl.c]
        col_indices = [tcols.index(c) for c in valid_cols]
        batch = [
            {c: _decode_cell(row[idx]) for c, idx in zip(valid_cols, col_indices) if idx < len(row)}
            for row in (tdata.get("rows") or [])
        ]
        prepared_batches[tbl.name] = _transform_logical_batch_with_guards(
            tbl.name, batch, security_floor, secrets_dict, new_tombstones
        )
    if security_floor and "system_configs" in prepared_batches:
        prepared_batches["system_configs"] = _merge_logical_system_configs_floor(
            prepared_batches["system_configs"], security_floor, new_tombstones, secrets_dict
        )
    for tbl in sorted_tables:
        if tbl.name in prepared_batches:
            prepared_batches[tbl.name] = _ensure_encrypted_batch_cells(
                tbl, prepared_batches[tbl.name], secrets_dict
            )

    dialect_name = str(getattr(getattr(target_engine, "dialect", None), "name", "unknown"))
    rollback_handle: dict[str, Any] = {"dialect": dialect_name}
    if dialect_name == "mysql":
        shadow_md = MetaData()
        shadow_tag = _secrets.token_hex(4)
        created_shadows: list[str] = []
        swapped_tables: list[tuple[str, str, str]] = []
        renamed_done = False
        with target_engine.begin() as conn:
            existing = set(sa_inspect(conn).get_table_names())
            prev_alembic = _read_alembic_version(conn, existing)
            conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            try:
                for tbl in sorted_tables:
                    if tbl.name not in existing or tbl.name not in prepared_batches:
                        continue
                    shadow_name = _safe_temp_table_name("_cas_sh", shadow_tag, tbl.name)
                    old_name = _safe_temp_table_name("_cas_ol", shadow_tag, tbl.name)
                    conn.execute(text(f"CREATE TABLE `{shadow_name}` LIKE `{tbl.name}`"))
                    created_shadows.append(shadow_name)
                    batch = prepared_batches[tbl.name]
                    if batch:
                        shadow_tbl = _build_raw_insert_table(tbl, shadow_md, shadow_name)
                        conn.execute(shadow_tbl.insert(), batch)
                    restored_counts[tbl.name] = len(batch)
                    swapped_tables.append((tbl.name, shadow_name, old_name))
                if swapped_tables:
                    rename_parts = ", ".join(
                        f"`{orig}` TO `{old}`, `{sh}` TO `{orig}`" for orig, sh, old in swapped_tables
                    )
                    conn.execute(text(f"RENAME TABLE {rename_parts}"))
                    renamed_done = True
                _write_alembic_version(conn, existing, snapshot_obj.get("alembic_version"))
                rollback_handle = {
                    "dialect": "mysql",
                    "shadow_tag": shadow_tag,
                    "swapped_tables": swapped_tables,
                    "prev_alembic_version": prev_alembic,
                }
            except Exception:
                if renamed_done and swapped_tables:
                    try:
                        _reverse_mysql_rename(conn, shadow_tag, swapped_tables)
                        _write_alembic_version(conn, existing, prev_alembic)
                    except Exception as rev_exc:
                        logger.error("reverse mysql rename after failure failed: %s", rev_exc)
                for sh in created_shadows:
                    try:
                        conn.execute(text(f"DROP TABLE IF EXISTS `{sh}`"))
                    except Exception as drop_exc:
                        logger.debug("cleanup shadow table %s skipped: %s", sh, drop_exc)
                raise
            finally:
                conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
    else:
        raw_md = MetaData()
        with target_engine.begin() as conn:
            existing = set(sa_inspect(conn).get_table_names())
            prev_alembic = _read_alembic_version(conn, existing)
            prev_tables = _capture_raw_tables_for_rollback(
                conn, existing, sorted_tables, set(prepared_batches.keys())
            )
            if dialect_name == "sqlite":
                conn.execute(text("PRAGMA foreign_keys=OFF"))
            try:
                for tbl in reversed(sorted_tables):
                    if tbl.name in existing and tbl.name in prepared_batches:
                        conn.execute(tbl.delete())
                for tbl in sorted_tables:
                    if tbl.name not in existing or tbl.name not in prepared_batches:
                        continue
                    batch = prepared_batches[tbl.name]
                    if batch:
                        raw_tbl = _build_raw_insert_table(tbl, raw_md, tbl.name)
                        conn.execute(raw_tbl.insert(), batch)
                    restored_counts[tbl.name] = len(batch)
                _write_alembic_version(conn, existing, snapshot_obj.get("alembic_version"))
                rollback_handle = {
                    "dialect": dialect_name,
                    "prev_tables": prev_tables,
                    "prev_alembic_version": prev_alembic,
                }
            finally:
                if dialect_name == "sqlite":
                    conn.execute(text("PRAGMA foreign_keys=ON"))

    return {
        "ok": True,
        "dialect": dialect_name,
        "shadow_staged": True,
        "restored_tables": restored_counts,
        "total_rows": sum(restored_counts.values()),
        "rollback_handle": rollback_handle,
        **dec_info,
    }


def inspect_mysql_snapshot(path):
    from app.services._parts_b7_fix3.snapshot import inspect_snapshot
    return inspect_snapshot(path)


def require_restore_budget(path):
    from app.services._parts_b7_fix3.snapshot import restore_budget
    budget = restore_budget()
    if path.stat().st_size > budget:
        raise ValueError(f"database.mysql.json 超过当前可用内存的恢复预算（{budget} 字节），已停止整库恢复")
