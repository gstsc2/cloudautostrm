"""Comprehensive SQLite & MySQL logical snapshot secret scrubbing for `include_secrets=False` backups (Phase 4-3 C-03)."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Callable

from app.core.crypto import decrypt_secret, is_encrypted
from app.core.net_safety import mask_secrets, mask_url_credentials, scrub_sensitive_text

logger = logging.getLogger(__name__)

# Tables wiped completely in `include_secrets=False` snapshots (ephemeral leases, sessions, tokens, locks).
SCRUB_DELETE_TABLES: frozenset[str] = frozenset(
    {
        "drama_slot_writer_leases",
        "drama_slot_cutover_ops",
        "refresh_tokens",
        "push_subscriptions",
        "drive_account_token_locks",
        "dl2_strict_leases",
        "playback_temp_shares",
        "routing_v2_leases",
        "routing_v2_strict_leases",
        "admission_security_ledger",
        "sync_task_locks",
        "monitor_organize_task_locks",
    }
)

_SECRET_SUBSTRINGS: tuple[str, ...] = (
    "cookie",
    "password",
    "passwd",
    "token",
    "secret",
    "authorization",
    "api_key",
    "apikey",
    "auth",
    "sson",
    "session_key",
    "sessionkey",
    "bduss",
    "stoken",
    "pass",
    "device_key",
    "devicekey",
    "sign",
    "cred",
)

# Real ORM tables & their JSON / text / IP columns verified against `Base.metadata.sorted_tables`.
_LOG_AND_SNAPSHOT_JSON_COLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("agent_messages", ("tool_calls_json", "meta_json")),
    ("agent_action_approvals", ("arguments_json", "result_json")),
    ("operation_logs", ("detail_json",)),
    ("task_executions", ("adapter_snapshot", "plugins_snapshot")),
    ("task_execution_log_entries", ("data_json",)),
    ("sync_executions", ("stats_json",)),
    ("sync_execution_log_entries", ("data_json",)),
    ("media_refresh_logs", ("detail_json",)),
    ("monitor_organize_runs", ("stats_json",)),
    ("monitor_organize_tasks", ("refresh_config", "post_actions_json")),
    ("dl302_cas_tasks", ("options_json",)),
    ("dl302_cas_task_items", ("rapid_detail_json",)),
    ("strm_sync_state", ("last_result_json",)),
    ("edge_gateway_nodes", ("last_heartbeat_meta_json",)),
    ("tasks", ("extra_json",)),
    ("drama_episode_slot_conflicts", ("detail_json",)),
)

_LOG_AND_SNAPSHOT_TEXT_COLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("agent_messages", ("content",)),
    ("agent_action_approvals", ("summary",)),
    ("operation_logs", ("summary", "error_message")),
    ("operation_log_entries", ("message",)),
    ("audit_logs", ("summary", "detail", "error_message")),
    ("task_executions", ("message", "run_log", "tree_summary")),
    ("task_execution_log_entries", ("message",)),
    ("task_execution_files", ("reason",)),
    ("sync_executions", ("message", "run_log", "cancel_message")),
    ("sync_execution_log_entries", ("message",)),
    ("sync_execution_files", ("message",)),
    ("media_refresh_logs", ("message",)),
    ("monitor_organize_runs", ("log_text", "message")),
    ("monitor_organize_plan_items", ("reason", "error")),
    ("monitor_file_records", ("last_error",)),
    ("monitor_sources", ("last_error", "last_scan_summary")),
    ("monitor_organize_tasks", ("last_error",)),
    ("playback_records", ("error_reason", "resolve_reason", "user_agent")),
    ("dl302_cas_tasks", ("last_error",)),
    ("dl302_cas_task_items", ("last_error",)),
    ("storage_mutation_envelopes", ("last_error",)),
    ("routing_policy_revisions", ("go_snapshot_error",)),
    ("strm_sync_state", ("last_error",)),
    ("telegram_bot_states", ("last_error",)),
    ("edge_gateway_nodes", ("last_webhook_error",)),
    ("subreq_requests", ("reject_reason",)),
    ("rss_subscriptions", ("last_error",)),
    ("rss_items", ("error_message",)),
    ("invalid_share_links", ("message",)),
    ("share_preview_batch_cache", ("message",)),
    ("douban_subscriptions", ("last_error",)),
    ("keyword_subscriptions", ("last_error",)),
    ("tmdb_subscriptions", ("last_error",)),
    ("hdhive_accounts", ("last_error", "last_checkin_result")),
    ("external_media_targets", ("last_error",)),
    ("plugin_configs", ("last_error",)),
    ("sync_plugin_configs", ("last_error",)),
    ("strm_scrape_items", ("error",)),
    ("tmdb_media_cache", ("last_error",)),
)

_CLEAR_IP_COLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("audit_logs", ("ip",)),
    ("playback_records", ("client_ip",)),
    ("edge_gateway_nodes", ("last_ip",)),
)


def _scrub_url_value(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return scrub_sensitive_text(mask_secrets(mask_url_credentials(text)), max_len=max(len(text), 512))


def _scrub_text_value(raw: str | None) -> str:
    text = str(raw or "")
    if not text:
        return ""
    return scrub_sensitive_text(mask_secrets(mask_url_credentials(text)), max_len=max(len(text), 4096))


def _scrub_strings_recursive(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _scrub_strings_recursive(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_scrub_strings_recursive(item) for item in node]
    if isinstance(node, str):
        return _scrub_text_value(node)
    return node


def _scrub_json_blob(raw: str | None, redact_nested_fn: Callable[[Any], Any]) -> str:
    if not raw:
        return "{}"
    plain = str(raw)
    if is_encrypted(plain):
        try:
            plain = decrypt_secret(plain) or ""
        except Exception as exc:
            logger.debug("scrub json decrypt failed: %s", exc)
            return "{}"
    try:
        parsed = json.loads(plain)
        redacted = redact_nested_fn(parsed)
        return json.dumps(_scrub_strings_recursive(redacted), ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def _scrub_drive_account_config_str(
    raw_cfg: str | None,
    backup_secret_config_keys: frozenset[str],
    redact_nested_fn: Callable[[Any], Any],
) -> str:
    cleaned_cfg: dict[str, Any] = {}
    if not raw_cfg:
        return "{}"
    plain_cfg = str(raw_cfg)
    if is_encrypted(plain_cfg):
        try:
            plain_cfg = decrypt_secret(plain_cfg) or ""
        except Exception as exc:
            logger.debug("脱敏备份副本解密 drive_accounts.config_json 失败 err=%s", exc)
            return "{}"
    if not plain_cfg:
        return "{}"
    try:
        parsed = json.loads(plain_cfg)
        if isinstance(parsed, dict):
            for k, v in redact_nested_fn(parsed).items():
                kl = str(k).lower()
                if kl in backup_secret_config_keys or any(w in kl for w in _SECRET_SUBSTRINGS):
                    continue
                cleaned_cfg[k] = _scrub_strings_recursive(v)
    except Exception as exc:
        logger.debug("脱敏备份副本解析 drive_accounts.config_json 失败 err=%s", exc)
        return "{}"
    return json.dumps(cleaned_cfg, ensure_ascii=False)


def _scrub_dl302_config_kv(dl_kv: str | None) -> str:
    if not dl_kv:
        return ""
    from app.services.dl302_settings import (
        DL302_DL2_URL_TOKEN_KEY,
        parse_dl302_config_kv,
        serialize_dl302_config_kv,
    )

    kv_map = parse_dl302_config_kv(str(dl_kv))
    for kv_k in list(kv_map.keys()):
        kv_kl = str(kv_k or "").strip().lower()
        kv_v = str(kv_map.get(kv_k) or "")
        if kv_k == DL302_DL2_URL_TOKEN_KEY or any(
            w in kv_kl for w in ("token", "secret", "password", "passwd", "api_key", "cookie", "bduss", "sson", "auth")
        ):
            kv_map.pop(kv_k, None)
        elif kv_v:
            kv_map[kv_k] = _scrub_text_value(kv_v)
    return serialize_dl302_config_kv(kv_map)


def _is_deleted_system_config_key(key: str) -> bool:
    kl = str(key or "").strip().lower()
    return (
        kl.startswith("license_")
        or "installation_id" in kl
        or kl == "openlist_mount_mappings"
        or kl == "token_refresh_unknown_states"
        or kl.startswith("token_refresh_guard:")
        or kl.startswith("token_refresh_tombstone:")
        or kl.startswith("token_refresh_consumed")
    )


def _table_cols(cur: sqlite3.Cursor, tbl: str) -> set[str]:
    return {str(r[1]) for r in cur.execute(f'PRAGMA table_info("{tbl}")').fetchall()}


def _scrub_accounts_and_targets(
    cur: sqlite3.Cursor,
    tables: set[str],
    backup_secret_config_keys: frozenset[str],
    redact_nested_fn: Callable[[Any], Any],
    redact_system_config_fn: Callable[[str, str], str],
) -> None:
    if "drive_accounts" in tables:
        cols = _table_cols(cur, "drive_accounts")
        sel_cols = ["id"]
        has_cfg = "config_json" in cols
        has_cookie = "cookie" in cols
        has_profile = "profile_json" in cols
        has_err = "last_error" in cols
        if has_cfg:
            sel_cols.append("config_json")
        if has_profile:
            sel_cols.append("profile_json")
        if has_err:
            sel_cols.append("last_error")
        for row_vals in cur.execute(f"SELECT {', '.join(sel_cols)} FROM drive_accounts").fetchall():
            acc_id = row_vals[0]
            idx = 1
            upd_sets: list[str] = []
            upd_params: list[Any] = []
            if has_cookie:
                upd_sets.append("cookie = ''")
            if has_cfg:
                raw_cfg = row_vals[idx]
                idx += 1
                upd_sets.append("config_json = ?")
                upd_params.append(_scrub_drive_account_config_str(raw_cfg, backup_secret_config_keys, redact_nested_fn))
            if has_profile:
                raw_prof = row_vals[idx]
                idx += 1
                if raw_prof:
                    upd_sets.append("profile_json = ?")
                    upd_params.append(_scrub_json_blob(str(raw_prof), redact_nested_fn))
            if has_err:
                raw_err = row_vals[idx]
                if raw_err:
                    upd_sets.append("last_error = ?")
                    upd_params.append(scrub_sensitive_text(str(raw_err), max_len=240))
            if upd_sets:
                upd_params.append(acc_id)
                cur.execute(f"UPDATE drive_accounts SET {', '.join(upd_sets)} WHERE id = ?", upd_params)

    for mt_tbl in ("external_media_targets", "media_targets"):
        if mt_tbl not in tables:
            continue
        cols = _table_cols(cur, mt_tbl)
        sets = [f"{c} = ''" for c in ("token", "password", "secret", "api_key") if c in cols]
        if sets:
            cur.execute(f"UPDATE {mt_tbl} SET " + ", ".join(sets))
        if "url" in cols:
            for mt_id, mt_url in cur.execute(f"SELECT id, url FROM {mt_tbl} WHERE url IS NOT NULL AND url != ''").fetchall():
                cur.execute(f"UPDATE {mt_tbl} SET url = ? WHERE id = ?", (_scrub_url_value(mt_url), mt_id))
        if "extra_config_json" in cols:
            for mt_id, raw_extra in cur.execute(f"SELECT id, extra_config_json FROM {mt_tbl} WHERE extra_config_json IS NOT NULL AND extra_config_json != ''").fetchall():
                cur.execute(f"UPDATE {mt_tbl} SET extra_config_json = ? WHERE id = ?", (_scrub_json_blob(str(raw_extra), redact_nested_fn), mt_id))

    if "notification_settings" in tables:
        cur.execute("UPDATE notification_settings SET config_json = '{}' WHERE config_json IS NOT NULL")

    if "system_configs" in tables:
        cols_sc = _table_cols(cur, "system_configs")
        val_col = "config_json" if "config_json" in cols_sc else ("config_value" if "config_value" in cols_sc else "")
        if val_col:
            for sc_id, sc_key, sc_raw in cur.execute(f"SELECT id, config_key, {val_col} FROM system_configs").fetchall():
                key_str = str(sc_key or "")
                if _is_deleted_system_config_key(key_str):
                    cur.execute("DELETE FROM system_configs WHERE id = ?", (sc_id,))
                    continue
                if sc_raw is None:
                    continue
                if is_encrypted(sc_raw):
                    cur.execute(f"UPDATE system_configs SET {val_col} = '{{}}' WHERE id = ?", (sc_id,))
                else:
                    redacted = redact_system_config_fn(key_str, str(sc_raw)) or "{}"
                    cur.execute(f"UPDATE system_configs SET {val_col} = ? WHERE id = ?", (_scrub_text_value(redacted), sc_id))


def _scrub_workflows_and_integrations(
    cur: sqlite3.Cursor,
    tables: set[str],
    redact_nested_fn: Callable[[Any], Any],
) -> None:
    if "users" in tables and "hashed_password" in _table_cols(cur, "users"):
        cur.execute("UPDATE users SET hashed_password = ''")
    for wf_tbl in ("workflows", "workflow_definitions"):
        if wf_tbl not in tables:
            continue
        cols = _table_cols(cur, wf_tbl)
        if "webhook_token" in cols:
            cur.execute(f"UPDATE {wf_tbl} SET webhook_token = NULL WHERE webhook_token IS NOT NULL")
        for jcol in ("config_json", "nodes_json", "steps_json", "trigger_config_json", "definition_json"):
            if jcol in cols:
                for wid, wval in cur.execute(f"SELECT id, {jcol} FROM {wf_tbl} WHERE {jcol} IS NOT NULL AND {jcol} != ''").fetchall():
                    cur.execute(f"UPDATE {wf_tbl} SET {jcol} = ? WHERE id = ?", (_scrub_json_blob(str(wval), redact_nested_fn), wid))
    if "workflow_runs" in tables:
        cols = _table_cols(cur, "workflow_runs")
        for jcol in ("trigger_payload_json", "payload_json", "context_json", "result_json", "steps_json", "step_results_json"):
            if jcol in cols:
                for rid, rval in cur.execute(f"SELECT id, {jcol} FROM workflow_runs WHERE {jcol} IS NOT NULL AND {jcol} != ''").fetchall():
                    cur.execute(f"UPDATE workflow_runs SET {jcol} = ? WHERE id = ?", (_scrub_json_blob(str(rval), redact_nested_fn), rid))
        for tcol in ("error_message", "logs", "summary"):
            if tcol in cols:
                for rid, tval in cur.execute(f"SELECT id, {tcol} FROM workflow_runs WHERE {tcol} IS NOT NULL AND {tcol} != ''").fetchall():
                    cur.execute(f"UPDATE workflow_runs SET {tcol} = ? WHERE id = ?", (_scrub_text_value(str(tval)), rid))

    if "tmdb_settings" in tables:
        cur.execute("UPDATE tmdb_settings SET config_json = '{}' WHERE config_json IS NOT NULL")
    if "openlist_settings" in tables:
        cols = _table_cols(cur, "openlist_settings")
        if "token" in cols:
            cur.execute("UPDATE openlist_settings SET token = NULL WHERE token IS NOT NULL")
        if "url" in cols:
            for oid, ourl in cur.execute("SELECT id, url FROM openlist_settings WHERE url IS NOT NULL AND url != ''").fetchall():
                cur.execute("UPDATE openlist_settings SET url = ? WHERE id = ?", (_scrub_url_value(ourl), oid))
    if "rss_subscriptions" in tables and "feed_url" in _table_cols(cur, "rss_subscriptions"):
        for rid, furl in cur.execute("SELECT id, feed_url FROM rss_subscriptions WHERE feed_url IS NOT NULL AND feed_url != ''").fetchall():
            cur.execute("UPDATE rss_subscriptions SET feed_url = ? WHERE id = ?", (_scrub_url_value(furl), rid))
    if "rss_items" in tables and "link" in _table_cols(cur, "rss_items"):
        for rid, link in cur.execute("SELECT id, link FROM rss_items WHERE link IS NOT NULL AND link != ''").fetchall():
            cur.execute("UPDATE rss_items SET link = ? WHERE id = ?", (_scrub_url_value(link), rid))
    if "resource_search_sources" in tables and "config_json" in _table_cols(cur, "resource_search_sources"):
        for rs_id, rs_raw in cur.execute("SELECT id, config_json FROM resource_search_sources").fetchall():
            if rs_raw:
                cur.execute("UPDATE resource_search_sources SET config_json = ? WHERE id = ?", (_scrub_json_blob(str(rs_raw), redact_nested_fn), rs_id))
    if "hdhive_accounts" in tables:
        cols = _table_cols(cur, "hdhive_accounts")
        sets = [f"{c} = NULL" for c in ("app_secret", "access_token", "refresh_token") if c in cols]
        if sets:
            cur.execute("UPDATE hdhive_accounts SET " + ", ".join(sets))
        if "base_url" in cols:
            for hid, hurl in cur.execute("SELECT id, base_url FROM hdhive_accounts WHERE base_url IS NOT NULL AND base_url != ''").fetchall():
                cur.execute("UPDATE hdhive_accounts SET base_url = ? WHERE id = ?", (_scrub_url_value(hurl), hid))
    for cfg_tbl in ("plugin_configs", "sync_plugin_configs", "subreq_channel_states"):
        if cfg_tbl not in tables:
            continue
        cols = _table_cols(cur, cfg_tbl)
        if "config_json" in cols:
            cur.execute(f"UPDATE {cfg_tbl} SET config_json = '{{}}' WHERE config_json IS NOT NULL")
        if "default_task_config_json" in cols:
            cur.execute(f"UPDATE {cfg_tbl} SET default_task_config_json = '{{}}' WHERE default_task_config_json IS NOT NULL")
    if "subreq_requests" in tables and "reply_token" in _table_cols(cur, "subreq_requests"):
        cur.execute("UPDATE subreq_requests SET reply_token = NULL WHERE reply_token IS NOT NULL")


def _scrub_runtime_and_logs(
    cur: sqlite3.Cursor,
    tables: set[str],
    redact_nested_fn: Callable[[Any], Any],
) -> None:
    if "dl302_settings" in tables:
        cols = _table_cols(cur, "dl302_settings")
        if "config_kv" in cols:
            for dl_id, dl_kv in cur.execute("SELECT id, config_kv FROM dl302_settings").fetchall():
                if dl_kv:
                    cur.execute("UPDATE dl302_settings SET config_kv = ? WHERE id = ?", (_scrub_dl302_config_kv(str(dl_kv)), dl_id))
        if "proxy_targets_json" in cols:
            for dl_id, raw_pt in cur.execute("SELECT id, proxy_targets_json FROM dl302_settings WHERE proxy_targets_json IS NOT NULL AND proxy_targets_json != ''").fetchall():
                cur.execute("UPDATE dl302_settings SET proxy_targets_json = ? WHERE id = ?", (_scrub_json_blob(str(raw_pt), redact_nested_fn), dl_id))

    if "edge_gateway_nodes" in tables:
        cols = _table_cols(cur, "edge_gateway_nodes")
        edge_sets = [expr for col, expr in (("secret_encrypted", "secret_encrypted = ''"), ("prev_secret_encrypted", "prev_secret_encrypted = NULL"), ("prev_secret_expires_at", "prev_secret_expires_at = NULL")) if col in cols]
        if edge_sets:
            cur.execute("UPDATE edge_gateway_nodes SET " + ", ".join(edge_sets))
        for ucol in ("invalidate_webhook_url", "admin_url"):
            if ucol in cols:
                for eid, eurl in cur.execute(f"SELECT id, {ucol} FROM edge_gateway_nodes WHERE {ucol} IS NOT NULL AND {ucol} != ''").fetchall():
                    cur.execute(f"UPDATE edge_gateway_nodes SET {ucol} = ? WHERE id = ?", (_scrub_url_value(eurl), eid))

    for lease_tbl in SCRUB_DELETE_TABLES:
        if lease_tbl in tables:
            cur.execute(f'DELETE FROM "{lease_tbl}"')
    if "telegram_bot_sessions" in tables and "context_json" in _table_cols(cur, "telegram_bot_sessions"):
        cur.execute("UPDATE telegram_bot_sessions SET context_json = '{}' WHERE context_json IS NOT NULL")

    if "tasks" in tables:
        cols = _table_cols(cur, "tasks")
        for ucol in ("shareurl", "shareurl_ban"):
            if ucol in cols:
                for tid, tval in cur.execute(f"SELECT id, {ucol} FROM tasks WHERE {ucol} IS NOT NULL AND {ucol} != ''").fetchall():
                    cur.execute(f"UPDATE tasks SET {ucol} = ? WHERE id = ?", (_scrub_url_value(str(tval)), tid))

    for tbl, ip_cols in _CLEAR_IP_COLS:
        if tbl not in tables:
            continue
        cols = _table_cols(cur, tbl)
        for col in ip_cols:
            if col in cols:
                cur.execute(f'UPDATE "{tbl}" SET "{col}" = \'\' WHERE "{col}" IS NOT NULL')

    for tbl, json_cols in _LOG_AND_SNAPSHOT_JSON_COLS:
        if tbl not in tables:
            continue
        cols = _table_cols(cur, tbl)
        for col in json_cols:
            if col in cols:
                for lid, lval in cur.execute(f'SELECT rowid, "{col}" FROM "{tbl}" WHERE "{col}" IS NOT NULL AND "{col}" != \'\'').fetchall():
                    cur.execute(f'UPDATE "{tbl}" SET "{col}" = ? WHERE rowid = ?', (_scrub_json_blob(str(lval), redact_nested_fn), lid))

    for tbl, text_cols in _LOG_AND_SNAPSHOT_TEXT_COLS:
        if tbl not in tables:
            continue
        cols = _table_cols(cur, tbl)
        for col in text_cols:
            if col in cols:
                for lid, lval in cur.execute(f'SELECT rowid, "{col}" FROM "{tbl}" WHERE "{col}" IS NOT NULL AND "{col}" != \'\'').fetchall():
                    cur.execute(f'UPDATE "{tbl}" SET "{col}" = ? WHERE rowid = ?', (_scrub_text_value(str(lval)), lid))


SLOT_RUNTIME_TABLES = frozenset({"drama_slot_writer_leases", "drama_slot_cutover_ops"})
SLOT_CONTROL = "drama_slot_cutover_controls"


def scrub_slot_control(row):
    # Only published routes and progress marks survive. Never resume an interrupted operation.
    if row.get("phase") not in {"idle", "active"} or row.get("active_op_id"):
        row["phase"] = "blocked"
    for key in ("active_op_id", "owner_token", "lease_until"):
        if key in row:
            row[key] = None
    return row


def scrub_slot_runtime(conn):
    """Apply on the copy only, including credential-bearing exports and older restore inputs."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.execute("PRAGMA secure_delete=ON")
    with conn:
        for table in SLOT_RUNTIME_TABLES & tables:
            conn.execute(f'DELETE FROM "{table}"')
        if SLOT_CONTROL in tables:
            conn.execute("""UPDATE drama_slot_cutover_controls
                SET phase=CASE WHEN phase IN ('idle','active') AND active_op_id IS NULL
                               THEN phase ELSE 'blocked' END,
                    active_op_id=NULL, owner_token=NULL, lease_until=NULL""")
    # drama_progress_marks contains scoped hashes and episode evidence, never credentials.


def scrub_sqlite_snapshot_secrets_full(
    conn: sqlite3.Connection,
    *,
    backup_secret_config_keys: frozenset[str],
    redact_nested_fn: Callable[[Any], Any],
    redact_system_config_fn: Callable[[str, str], str],
) -> None:
    """Scrub ALL credential/token/URL/log/license columns from a cloned SQLite snapshot and VACUUM freelist pages."""
    scrub_slot_runtime(conn)
    cur = conn.cursor()
    cur.execute("PRAGMA secure_delete=ON")
    try:
        cur.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as exc:
        logger.debug("scrub journal_mode=DELETE skipped: %s", exc)
    tables = {row[0] for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    _scrub_accounts_and_targets(cur, tables, backup_secret_config_keys, redact_nested_fn, redact_system_config_fn)
    _scrub_workflows_and_integrations(cur, tables, redact_nested_fn)
    _scrub_runtime_and_logs(cur, tables, redact_nested_fn)
    conn.commit()
    # Mandatory VACUUM to wipe SQLite freelist & B-tree leaf page remnants so binary sentinel scan yields 0 leaks.
    conn.execute("VACUUM")


def scrub_logical_snapshot_row(
    table_name: str,
    cols: list[str],
    values: list[Any],
    *,
    backup_secret_config_keys: frozenset[str],
    redact_nested_fn: Callable[[Any], Any],
    redact_system_config_fn: Callable[[str, str], str],
) -> list[Any] | None:
    """Shared row-level scrubber for MySQL logical snapshots (`include_secrets=False`), matching `scrub_sqlite.py` 1:1.

    Returns `None` if the row must be dropped completely (e.g. `license_*` or `token_refresh_*` in `system_configs`).
    """
    if table_name in SCRUB_DELETE_TABLES:
        return None
    if table_name == SLOT_CONTROL:
        return list(scrub_slot_control(dict(zip(cols, values))).values())
    out = list(values)
    col_idx = {c: i for i, c in enumerate(cols)}

    if table_name == "system_configs":
        k_idx = col_idx.get("config_key")
        key_str = str(out[k_idx] or "") if k_idx is not None else ""
        if _is_deleted_system_config_key(key_str):
            return None
        for vcol in ("config_json", "config_value"):
            if vcol in col_idx and out[col_idx[vcol]] is not None:
                raw_v = str(out[col_idx[vcol]])
                if is_encrypted(raw_v):
                    out[col_idx[vcol]] = "{}"
                else:
                    redacted = redact_system_config_fn(key_str, raw_v) or "{}"
                    try:
                        parsed = json.loads(redacted)
                        out[col_idx[vcol]] = json.dumps(_scrub_strings_recursive(redact_nested_fn(parsed)), ensure_ascii=False)
                    except (TypeError, ValueError):
                        out[col_idx[vcol]] = _scrub_text_value(redacted)
        return out

    if table_name == "users" and "hashed_password" in col_idx:
        out[col_idx["hashed_password"]] = ""
    elif table_name == "drive_accounts":
        if "cookie" in col_idx:
            out[col_idx["cookie"]] = ""
        if "config_json" in col_idx:
            out[col_idx["config_json"]] = _scrub_drive_account_config_str(
                out[col_idx["config_json"]], backup_secret_config_keys, redact_nested_fn
            )
        if "profile_json" in col_idx and out[col_idx["profile_json"]]:
            out[col_idx["profile_json"]] = _scrub_json_blob(str(out[col_idx["profile_json"]]), redact_nested_fn)
        if "last_error" in col_idx and out[col_idx["last_error"]]:
            out[col_idx["last_error"]] = scrub_sensitive_text(str(out[col_idx["last_error"]]), max_len=240)
    elif table_name in {"external_media_targets", "media_targets"}:
        for sc in ("token", "password", "secret", "api_key"):
            if sc in col_idx:
                out[col_idx[sc]] = ""
        if "url" in col_idx and isinstance(out[col_idx["url"]], str):
            out[col_idx["url"]] = _scrub_url_value(out[col_idx["url"]])
        if "extra_config_json" in col_idx and out[col_idx["extra_config_json"]]:
            out[col_idx["extra_config_json"]] = _scrub_json_blob(str(out[col_idx["extra_config_json"]]), redact_nested_fn)
    elif table_name == "hdhive_accounts":
        for sc in ("app_secret", "access_token", "refresh_token"):
            if sc in col_idx:
                out[col_idx[sc]] = None
        if "base_url" in col_idx and isinstance(out[col_idx["base_url"]], str):
            out[col_idx["base_url"]] = _scrub_url_value(out[col_idx["base_url"]])
    elif table_name in {"notification_settings", "tmdb_settings", "plugin_configs", "sync_plugin_configs", "subreq_channel_states"}:
        if "config_json" in col_idx and out[col_idx["config_json"]] is not None:
            out[col_idx["config_json"]] = "{}"
        if "default_task_config_json" in col_idx and out[col_idx["default_task_config_json"]] is not None:
            out[col_idx["default_task_config_json"]] = "{}"
    elif table_name == "resource_search_sources":
        if "config_json" in col_idx and out[col_idx["config_json"]]:
            out[col_idx["config_json"]] = _scrub_json_blob(str(out[col_idx["config_json"]]), redact_nested_fn)
    elif table_name == "openlist_settings":
        if "token" in col_idx:
            out[col_idx["token"]] = None
        if "url" in col_idx and isinstance(out[col_idx["url"]], str):
            out[col_idx["url"]] = _scrub_url_value(out[col_idx["url"]])
    elif table_name == "dl302_settings":
        if "config_kv" in col_idx and out[col_idx["config_kv"]]:
            out[col_idx["config_kv"]] = _scrub_dl302_config_kv(str(out[col_idx["config_kv"]]))
        if "proxy_targets_json" in col_idx and out[col_idx["proxy_targets_json"]]:
            out[col_idx["proxy_targets_json"]] = _scrub_json_blob(str(out[col_idx["proxy_targets_json"]]), redact_nested_fn)
    elif table_name == "rss_subscriptions" and "feed_url" in col_idx and isinstance(out[col_idx["feed_url"]], str):
        out[col_idx["feed_url"]] = _scrub_url_value(out[col_idx["feed_url"]])
    elif table_name == "rss_items" and "link" in col_idx and isinstance(out[col_idx["link"]], str):
        out[col_idx["link"]] = _scrub_url_value(out[col_idx["link"]])
    elif table_name == "edge_gateway_nodes":
        for sc in ("secret_encrypted", "prev_secret_encrypted", "prev_secret_expires_at"):
            if sc in col_idx:
                out[col_idx[sc]] = "" if sc == "secret_encrypted" else None
        for ucol in ("invalidate_webhook_url", "admin_url"):
            if ucol in col_idx and isinstance(out[col_idx[ucol]], str):
                out[col_idx[ucol]] = _scrub_url_value(out[col_idx[ucol]])
    elif table_name in {"workflows", "workflow_definitions"}:
        if "webhook_token" in col_idx:
            out[col_idx["webhook_token"]] = None
        for jcol in ("config_json", "nodes_json", "steps_json", "trigger_config_json", "definition_json"):
            if jcol in col_idx and out[col_idx[jcol]]:
                out[col_idx[jcol]] = _scrub_json_blob(str(out[col_idx[jcol]]), redact_nested_fn)
    elif table_name == "workflow_runs":
        for jcol in ("trigger_payload_json", "payload_json", "context_json", "result_json", "steps_json", "step_results_json"):
            if jcol in col_idx and out[col_idx[jcol]]:
                out[col_idx[jcol]] = _scrub_json_blob(str(out[col_idx[jcol]]), redact_nested_fn)
        for tcol in ("error_message", "logs", "summary"):
            if tcol in col_idx and out[col_idx[tcol]]:
                out[col_idx[tcol]] = _scrub_text_value(str(out[col_idx[tcol]]))
    elif table_name == "subreq_requests" and "reply_token" in col_idx:
        out[col_idx["reply_token"]] = None
    elif table_name == "telegram_bot_sessions" and "context_json" in col_idx and out[col_idx["context_json"]] is not None:
        out[col_idx["context_json"]] = "{}"
    elif table_name == "tasks":
        for ucol in ("shareurl", "shareurl_ban"):
            if ucol in col_idx and isinstance(out[col_idx[ucol]], str):
                out[col_idx[ucol]] = _scrub_url_value(out[col_idx[ucol]])

    for tbl, ip_cols in _CLEAR_IP_COLS:
        if tbl == table_name:
            for col in ip_cols:
                if col in col_idx and out[col_idx[col]] is not None:
                    out[col_idx[col]] = ""
    for tbl, json_cols in _LOG_AND_SNAPSHOT_JSON_COLS:
        if tbl == table_name:
            for col in json_cols:
                if col in col_idx and out[col_idx[col]]:
                    out[col_idx[col]] = _scrub_json_blob(str(out[col_idx[col]]), redact_nested_fn)
    for tbl, text_cols in _LOG_AND_SNAPSHOT_TEXT_COLS:
        if tbl == table_name:
            for col in text_cols:
                if col in col_idx and out[col_idx[col]]:
                    out[col_idx[col]] = _scrub_text_value(str(out[col_idx[col]]))
    return out
