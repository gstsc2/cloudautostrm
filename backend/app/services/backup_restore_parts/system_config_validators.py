"""v3.1.0 ([P0-1]): 声明式配置导入的 SystemConfig 白名单校验与落库薄模块。"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted
from app.core.net_safety import is_masked_secret_placeholder, merge_preserved_secrets
from app.models.system_config import SystemConfig
from app.services.builtin_extensions import (
    BUILTIN_EXTENSIONS_CONFIG_KEY,
    validate_builtin_extensions_config_payload,
)

_SPECIAL_DICT_KEYS = frozenset(
    {
        "drama_quality_policy",
        "playback_first_play_config",
        "playback_accel_config",
        "drive_protocol_overrides",
        "drama_source_reputation",
    }
)

_STRICT_KEYS = {"runtime_memory_profile", "mediainfo_cache_service_config", "playback_risk_alert_config",
                "music_strm_plugin_config"}


def validate_playback_risk_alert_config(value: Any) -> dict[str, Any]:
    switches = {"enabled", "bypass_quiet_hours_for_critical"}
    int_limits = {
        "cooldown_seconds": (0, 86400),
        "ip_conflict_window_seconds": (1, 3600),
        "ip_conflict_threshold": (1, 1000),
        "surge_window_seconds": (1, 3600),
        "surge_threshold": (1, 1000),
        "failure_window_seconds": (1, 3600),
        "failure_min_samples": (1, 10000),
    }
    if not isinstance(value, dict):
        raise ValueError("playback_risk_alert_config 必须为 JSON 对象")
    for name, raw in value.items():
        if name in switches and type(raw) is bool:
            continue
        if name in int_limits and type(raw) is int and int_limits[name][0] <= raw <= int_limits[name][1]:
            continue
        if name == "failure_rate_pct" and type(raw) in (int, float) and 0 < float(raw) <= 100:
            continue
        raise ValueError(f"playback_risk_alert_config.{name} 字段或取值无效")
    return value


def _import_pt_qb(db: Session, row: SystemConfig | None, payload: Any, dry_run: bool, diff: dict[str, int]) -> bool:
    """The generic list merge is positional. Tracker credentials must follow source IDs."""
    from app.services.pt_qb.config_store import CONFIG, validate_pt_qb_config_for_import

    old = json.loads(row.config_json) if row and row.config_json else {}
    validated = validate_pt_qb_config_for_import(payload, old)
    change = "create" if not row else "unchanged" if old == validated else "update"
    diff[change] += 1
    if change == "unchanged":
        return False
    if not dry_run:
        if row is None:
            row = SystemConfig(config_key=CONFIG)
            db.add(row)
        row.config_json = json.dumps(validated, ensure_ascii=False)
    return True


def _import_music(db, payload, video_root, dry_run, diff):
    from app.db.config_store import read_config_raw, write_config_raw
    from app.services.music_strm.config_store import CONFIG, validate_config, video_settings

    validated = validate_config(payload, video_root=video_root or video_settings(db)["strm_root_dir"])
    old = read_config_raw(db, CONFIG, strict=True)
    diff["unchanged" if old == validated else "create" if old is None else "update"] += 1
    if old != validated and not dry_run:
        write_config_raw(db, CONFIG, validated)
    return old != validated


def import_declarative_system_configs(
    db: Session,
    raw_system_configs: dict[str, Any],
    *,
    video_root: str | None = None,
    allowed_keys: frozenset[str],
    dry_run: bool,
    ignore_non_whitelisted: bool,
    diff_entry: dict[str, int],
    skipped_keys: list[str],
    normalize_special_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    validate_node_fn: Callable[..., None],
    validate_url_fn: Callable[..., None],
) -> tuple[bool, bool]:
    """校验并按需应用 declarative config 的 system_configs 分区，返回 (accel_changed, builtin_ext_changed)。"""
    accel_config_changed = False
    builtin_ext_changed = False
    existing_sc = {r.config_key: r for r in db.scalars(select(SystemConfig)).all()}

    for k, v in raw_system_configs.items():
        key = str(k or "").strip()[:64]
        if not key:
            continue
        if key not in allowed_keys:
            if ignore_non_whitelisted:
                skipped_keys.append(key)
                continue
            raise ValueError(f"安全限制：不允许通过声明式配置导入修改未知或受保护系统配置键：{key}")
        if key not in _STRICT_KEYS and (v is None or is_masked_secret_placeholder(v)):
            continue

        val_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        if key not in _STRICT_KEYS and is_masked_secret_placeholder(val_str):
            continue
        try:
            incoming_obj = json.loads(val_str)
        except (TypeError, ValueError):
            incoming_obj = None

        if key == "music_strm_plugin_config":
            changed = _import_music(db, incoming_obj, video_root, dry_run, diff_entry)
            builtin_ext_changed = builtin_ext_changed or changed
            continue
        if key == "pt_qb_plugin_config":
            changed = _import_pt_qb(db, existing_sc.get(key), incoming_obj, dry_run, diff_entry)
            builtin_ext_changed = builtin_ext_changed or changed
            continue
        if key == "mediainfo_cache_service_config":
            from app.services.mediainfo_sha1_cache import validate_cache_config

            row = existing_sc.get(key)
            old_config = json.loads(decrypt_secret(row.config_json)) if row and row.config_json else {}
            incoming_obj = validate_cache_config(incoming_obj, old_config)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == "playback_risk_alert_config":
            incoming_obj = validate_playback_risk_alert_config(incoming_obj)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == "runtime_memory_profile":
            from app.services.runtime_memory_profile import validate_runtime_memory_profile

            incoming_obj = validate_runtime_memory_profile(incoming_obj)
            val_str = json.dumps(incoming_obj)
        elif key in _SPECIAL_DICT_KEYS:
            if not isinstance(incoming_obj, dict):
                raise ValueError(f"system_configs.{key} 必须为 JSON 对象")
            incoming_obj = normalize_special_fn(key, incoming_obj)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == BUILTIN_EXTENSIONS_CONFIG_KEY:
            incoming_obj = validate_builtin_extensions_config_payload(incoming_obj)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == "learned_title_aliases":
            from app.services.monitor_organize.learned_aliases import validate_learned_title_aliases_payload

            incoming_obj = validate_learned_title_aliases_payload(incoming_obj)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == "backup_schedule":
            if not isinstance(incoming_obj, dict):
                raise ValueError("system_configs.backup_schedule 必须为 JSON 对象")
            cleaned_bs: dict[str, Any] = {}
            for bk in ("enabled", "include_secrets", "_include_secrets_explicit"):
                if bk in incoming_obj and incoming_obj[bk] is not None:
                    if not isinstance(incoming_obj[bk], bool):
                        raise ValueError(f"system_configs.backup_schedule.{bk} 必须为布尔值（true/false）")
                    cleaned_bs[bk] = incoming_obj[bk]
            for ik, lo, hi in (("hour", 0, 23), ("minute", 0, 59), ("keep", 1, 60)):
                if ik in incoming_obj and incoming_obj[ik] is not None:
                    if isinstance(incoming_obj[ik], bool) or not isinstance(incoming_obj[ik], int):
                        raise ValueError(f"system_configs.backup_schedule.{ik} 必须为整数")
                    if not (lo <= incoming_obj[ik] <= hi):
                        raise ValueError(f"system_configs.backup_schedule.{ik} 超出允许范围 [{lo}, {hi}]")
                    cleaned_bs[ik] = incoming_obj[ik]
            # 声明式配置导入严禁绕过显式授权偷偷开启 include_secrets
            cleaned_bs.pop("_include_secrets_explicit", None)
            if cleaned_bs.get("include_secrets") is True:
                cleaned_bs["include_secrets"] = False
            incoming_obj = cleaned_bs
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == "monitor_organize.redundant_account_dirs":
            from app.services.monitor_organize.redundant import validate_account_redundant_settings

            if not isinstance(incoming_obj, dict):
                raise ValueError("system_configs.monitor_organize.redundant_account_dirs 必须为 JSON 对象")
            raw_custom_enabled = incoming_obj.get("custom_enabled", False)
            if not isinstance(raw_custom_enabled, bool):
                raise ValueError("system_configs.monitor_organize.redundant_account_dirs.custom_enabled 必须为布尔值")
            incoming_obj = validate_account_redundant_settings(
                db,
                custom_enabled=raw_custom_enabled,
                accounts=incoming_obj.get("accounts") if "accounts" in incoming_obj else {},
                check_conflicts=True,
            )
            val_str = json.dumps(incoming_obj, ensure_ascii=False)

        if key in existing_sc:
            old_raw = existing_sc[key].config_json or ""
            final_val = val_str
            if isinstance(incoming_obj, (dict, list)):
                was_encrypted = is_encrypted(old_raw)
                old_plain = decrypt_secret(old_raw) if was_encrypted else old_raw
                try:
                    old_obj = json.loads(old_plain) if old_plain else ({} if isinstance(incoming_obj, dict) else [])
                except (TypeError, ValueError):
                    old_obj = {} if isinstance(incoming_obj, dict) else []
                # ff has already validated the public URL and discarded cross-origin credentials.
                if key != "mediainfo_cache_service_config":
                    validate_node_fn(key, incoming_obj, old_obj, db=db)
                if isinstance(incoming_obj, dict) and isinstance(old_obj, dict):
                    merged_obj = (incoming_obj if key == "mediainfo_cache_service_config"
                                  else merge_preserved_secrets(incoming_obj, old_obj))
                    merged_json = json.dumps(merged_obj, ensure_ascii=False)
                    if merged_obj == old_obj:
                        diff_entry["unchanged"] += 1
                        continue
                    final_val = encrypt_secret(merged_json) if was_encrypted else merged_json
            else:
                if val_str.strip().lower().startswith(("http://", "https://", "socks5://", "socks5h://")):
                    validate_url_fn(val_str, field_label=f"system_configs.{key}")

            if existing_sc[key].config_json != final_val:
                diff_entry["update"] += 1
                if key == "playback_accel_config":
                    accel_config_changed = True
                if key == BUILTIN_EXTENSIONS_CONFIG_KEY:
                    builtin_ext_changed = True
                if not dry_run:
                    existing_sc[key].config_json = final_val
            else:
                diff_entry["unchanged"] += 1
        else:
            if isinstance(incoming_obj, (dict, list)):
                validate_node_fn(key, incoming_obj, None, db=db)
            elif val_str.strip().lower().startswith(("http://", "https://", "socks5://", "socks5h://")):
                validate_url_fn(val_str, field_label=f"system_configs.{key}")
            diff_entry["create"] += 1
            if key == "playback_accel_config":
                accel_config_changed = True
            if key == BUILTIN_EXTENSIONS_CONFIG_KEY:
                builtin_ext_changed = True
            if not dry_run:
                db.add(SystemConfig(config_key=key, config_json=val_str))

        if not dry_run and key == "runtime_memory_profile":
            from functools import partial
            from app.db.session import after_session_commit
            from app.services.runtime_memory_profile import apply_runtime_memory_profile

            after_session_commit(db, partial(apply_runtime_memory_profile, incoming_obj["mode"], bind=db.get_bind()))
        if not dry_run and key == "drive_protocol_overrides" and isinstance(incoming_obj, dict):
            from app.services.lsdir_engine.profiles import set_runtime_drive_protocol_overrides

            set_runtime_drive_protocol_overrides(incoming_obj)
        if not dry_run and key == "learned_title_aliases":
            from app.services.monitor_organize.learned_aliases import invalidate_learned_aliases_cache

            invalidate_learned_aliases_cache()

    return accel_config_changed, builtin_ext_changed


def import_declarative_dl302_settings(
    db: Session,
    raw_dl302: dict[str, Any],
    *,
    allowed_keys: tuple[str, ...] | frozenset[str],
    bool_keys: frozenset[str],
    dry_run: bool,
    diff_entry: dict[str, int],
    validate_url_fn: Callable[..., None],
    validate_strm_root_fn: Callable[[str], None],
) -> tuple[bool, bool]:
    """校验并按需应用 declarative config 的 dl302_settings 分区，返回 (dl302_changed, dl302_proxy_changed)。"""
    from app.core.errors import ApiError
    from app.services.dl302_settings import (
        GUANGYA_TRANSPORTS,
        PAN123_EPHEMERAL_PLAY_MODES,
        PAN123_TRANSPORTS,
        get_or_create_dl302_setting,
        load_dl302_config,
        update_dl302_setting,
        validate_proxy_targets,
    )

    cur_dl = load_dl302_config(get_or_create_dl302_setting(db))
    incoming_dl: dict[str, object] = {}
    for dk in allowed_keys:
        if dk not in raw_dl302:
            continue
        val = raw_dl302[dk]
        if dk in bool_keys and not isinstance(val, bool):
            raise ValueError(f"dl302_settings.{dk} 必须是布尔值 (true/false)")
        if dk == "copy_download_mode":
            if not isinstance(val, str) or val.strip() not in {"0", "1"}:
                raise ValueError("dl302_settings.copy_download_mode 仅支持 '0' 或 '1'")
            val = val.strip()
        if dk == "pan123_transport" and val is not None:
            if not isinstance(val, str) or val.strip().lower() not in PAN123_TRANSPORTS:
                raise ValueError("dl302_settings.pan123_transport 仅支持 'redirect'、'proxy' 或 'wan_proxy'")
            val = val.strip().lower()
        if dk == "pan123_ephemeral_play_mode" and val is not None:
            if not isinstance(val, str) or val.strip().lower() not in PAN123_EPHEMERAL_PLAY_MODES:
                raise ValueError("dl302_settings.pan123_ephemeral_play_mode 仅支持 'auto_on_50006'、'always' 或 'off'")
            val = val.strip().lower()
        if dk == "guangya_transport" and val is not None:
            if not isinstance(val, str) or val.strip().lower() not in GUANGYA_TRANSPORTS:
                raise ValueError("dl302_settings.guangya_transport 仅支持 'auto'、'redirect' 或 'proxy'")
            val = val.strip().lower()
        if dk == "dl2_url_token" and (val is None or is_masked_secret_placeholder(val)):
            continue
        if dk == "proxy_url" and isinstance(val, str) and is_masked_secret_placeholder(val):
            continue
        if dk == "proxy_targets":
            if not isinstance(val, list):
                raise ValueError("dl302_settings.proxy_targets 必须是数组")
            existing_targets = cur_dl.get("proxy_targets") if isinstance(cur_dl.get("proxy_targets"), list) else []
            existing_by_id = {
                str(t.get("id") or "").strip(): t
                for t in existing_targets
                if isinstance(t, dict) and str(t.get("id") or "").strip()
            }
            existing_by_name = {
                str(t.get("name") or "").strip(): t
                for t in existing_targets
                if isinstance(t, dict) and str(t.get("name") or "").strip()
            }
            prepared_targets: list[dict[str, Any]] = []
            for item_t in val:
                if not isinstance(item_t, dict):
                    raise ValueError("dl302_settings.proxy_targets 每项必须是 JSON 对象")
                t_copy = dict(item_t)
                raw_turl = str(t_copy.get("target_url") or t_copy.get("url") or "").strip()
                if raw_turl and ("***" in raw_turl):
                    tid = str(t_copy.get("id") or "").strip()
                    tname = str(t_copy.get("name") or "").strip()
                    prev = existing_by_id.get(tid) or existing_by_name.get(tname)
                    if isinstance(prev, dict) and str(prev.get("target_url") or "").strip():
                        t_copy["target_url"] = str(prev["target_url"]).strip()
                prepared_targets.append(t_copy)
            try:
                serialized_targets = validate_proxy_targets(prepared_targets)
            except ApiError as exc:
                raise ValueError(exc.message) from exc
            val = json.loads(serialized_targets or "[]")
        if dk in {"strm_prefix_url", "proxy_url"} and isinstance(val, str) and val.strip():
            validate_url_fn(val, field_label=f"dl302_settings.{dk}")
        if dk == "strm_root_dir" and isinstance(val, str) and val.strip():
            validate_strm_root_fn(val)
        if cur_dl.get(dk) != val:
            incoming_dl[dk] = val

    if incoming_dl:
        diff_entry["update"] = len(incoming_dl)
        dl302_proxy_changed = any(k in incoming_dl for k in ("proxy_targets", "intranet_cidrs", "strm_root_dir"))
        if not dry_run:
            update_dl302_setting(db, payload=incoming_dl)
        return True, dl302_proxy_changed
    diff_entry["unchanged"] = 1
    return False, False


def export_routing_settings(db: Session, dl302: dict) -> dict:
    from app.models.drive_account import DriveAccount
    from app.services.dl302_settings import get_dl302_setting_readonly, parse_dl302_config_kv
    from app.services.routing_orchestration import parse_stage2_guardrail_kv
    from app.services.routing_v2 import policy_store

    kv = parse_dl302_config_kv(getattr(get_dl302_setting_readonly(db), "config_kv", ""))
    guards = parse_stage2_guardrail_kv(kv)
    for key in ("trusted_proxy_cidrs", "entry_rate_limit_mode", "strict_lease_max_ips"):
        dl302[key] = guards[key]
    policy = policy_store.load_policy_v2(db)
    names = {str(aid): name for aid, name in db.execute(select(DriveAccount.id, DriveAccount.name))}
    return {"routing_policy_v2": policy.model_dump(mode="json"), "routing_account_names": names}


def _collect_live_always_proxy_anchors(
    db: Session,
    local: dict[int, Any],
    existing_nodes: list[Any],
) -> tuple[set[int], set[tuple[str, str]]]:
    """Collect currently active always_proxy accounts from both live RoutingPolicyV2 and DriveAccount.config_json."""
    from app.extensions.runtime.adapter_registry import AdapterRegistry

    live_ids: set[int] = set()
    live_anchors: set[tuple[str, str]] = set()

    def _add_anchor(drive_type: str, kind: str, value: Any) -> None:
        v = str(value or "").strip().casefold()
        dt = str(drive_type or "").strip().lower()
        if dt and v:
            live_anchors.add((dt, f"{kind}:{v}"))

    for node in existing_nodes:
        if getattr(node, "always_proxy", False) is True:
            aid = int(getattr(node, "account_id", 0) or 0)
            dt = str(getattr(node, "drive_type", "") or "").strip().lower()
            if aid > 0:
                live_ids.add(aid)
            _add_anchor(dt, "uid", getattr(node, "uid", ""))
            _add_anchor(dt, "identity", getattr(node, "identity_key", ""))
            acc = local.get(aid)
            if acc is not None:
                _add_anchor(acc.drive_type, "name", acc.name)

    for aid, acc in local.items():
        try:
            cfg = AdapterRegistry.parse_config_json(str(acc.drive_type or ""), acc.config_json, acc.cookie)
        except Exception as exc:
            logger.warning("parse drive account config skipped during always_proxy floor check aid=%s: %s", aid, exc)
            cfg = {}
        if isinstance(cfg, dict) and cfg.get("always_proxy") is True:
            live_ids.add(int(aid))
            _add_anchor(acc.drive_type, "name", acc.name)
            _add_anchor(acc.drive_type, "uid", cfg.get("uid") or cfg.get("user_id"))
            _add_anchor(acc.drive_type, "identity", cfg.get("identity_key") or cfg.get("account_identity_key"))
    return live_ids, live_anchors


def _node_matches_live_always_proxy(
    node: Any,
    local: dict[int, Any],
    live_ids: set[int],
    live_anchors: set[tuple[str, str]],
) -> bool:
    aid = int(getattr(node, "account_id", 0) or 0)
    if aid in live_ids:
        return True
    dt = str(getattr(node, "drive_type", "") or "").strip().lower()
    if not dt:
        return False
    for kind, raw in (
        ("uid", getattr(node, "uid", "")),
        ("identity", getattr(node, "identity_key", "")),
    ):
        v = str(raw or "").strip().casefold()
        if v and (dt, f"{kind}:{v}") in live_anchors:
            return True
    acc = local.get(aid)
    if acc is not None:
        v = str(acc.name or "").strip().casefold()
        if v and (str(acc.drive_type or "").strip().lower(), f"name:{v}") in live_anchors:
            return True
    return False


def _map_policy_accounts(db: Session, policy, names: dict, warnings: list[str]):
    from app.models.drive_account import DriveAccount
    from app.services.routing_v2 import policy_store, workbench

    local = {a.id: a for a in db.scalars(select(DriveAccount))}
    by_name = {(a.drive_type, a.name): a for a in local.values()}
    row = policy_store.latest(db)
    existing = policy_store.load_policy_v2(db).account_topology if row else workbench.legacy_nodes(db)
    live_ap_ids, live_ap_anchors = _collect_live_always_proxy_anchors(db, local, existing)
    mapped = {}
    ids = [node.account_id for node in policy.account_topology]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate routing account")
    for node in policy.account_topology:
        name = names.get(str(node.account_id))
        if name is not None and not isinstance(name, str):
            raise ValueError("Invalid routing account name")
        account = by_name.get((node.drive_type, name)) if name else local.get(node.account_id)
        if account is None or account.drive_type != node.drive_type:
            warnings.append(f"Skipping missing or mismatched routing account {node.account_id}")
            continue
        mapped[node.account_id] = account.id
    nodes = []
    for node in policy.account_topology:
        if node.account_id not in mapped:
            continue
        if any(source not in mapped for source in node.sources):
            warnings.append(f"Disabling routing account {node.account_id} with missing source")
            node.enabled = False
        node.sources = [mapped[source] for source in node.sources if source in mapped]
        node.account_id = mapped[node.account_id]
        if not node.always_proxy and _node_matches_live_always_proxy(node, local, live_ap_ids, live_ap_anchors):
            node.always_proxy = True
            warnings.append(f"已保持账号 {node.account_id} 的始终走服务器中转状态，未因旧配置倒退关闭")
        nodes.append(node)
    # A partial restore must not silently drop unrelated local accounts.
    restored = set(mapped.values())
    for n in existing:
        if n.account_id not in restored and n.account_id in local:
            if not n.always_proxy and _node_matches_live_always_proxy(n, local, live_ap_ids, live_ap_anchors):
                n.always_proxy = True
            nodes.append(n)
    policy.account_topology = nodes
    workbench.validate_identities(db, policy)


def import_routing_settings(db: Session, config: dict, diff: dict, *, dry_run: bool) -> list[str]:
    from ipaddress import ip_network
    from app.core.routing_v2_contracts import RoutingPolicyV2, compile_routing_policy_v2
    from app.services import routing_orchestration as routing
    from app.services.dl302_settings import (
        get_or_create_dl302_setting, parse_dl302_config_kv, serialize_dl302_config_kv,
    )
    from app.services.routing_v2 import lifecycle, policy_store

    warnings = []
    incoming = config.get("dl302_settings", {})
    if not isinstance(incoming, dict):
        raise ValueError("Invalid dl302_settings")
    keys = {"trusted_proxy_cidrs": routing.DL302_TRUSTED_PROXY_CIDRS_KEY,
            "entry_rate_limit_mode": routing.DL302_ENTRY_RATE_LIMIT_MODE_KEY,
            "strict_lease_max_ips": routing.DL302_STRICT_LEASE_MAX_IPS_KEY}
    updates = {}
    for key, kv_key in keys.items():
        if key not in incoming:
            continue
        value = incoming[key]
        if key == "trusted_proxy_cidrs":
            if not isinstance(value, list) or any(not isinstance(c, str) or not ip_network(c).prefixlen for c in value):
                raise ValueError("Invalid trusted_proxy_cidrs")
            value = ",".join(value)
        elif key == "entry_rate_limit_mode":
            if not isinstance(value, str) or value not in routing.VALID_ENTRY_LIMIT_MODES:
                raise ValueError("Invalid entry_rate_limit_mode")
        elif type(value) is not int or not 0 <= value <= 100:
            raise ValueError("Invalid strict_lease_max_ips")
        updates[kv_key] = str(value)

    policy = None
    if "routing_policy_v2" in config:
        from app.services.playback_sync import validate_fleet_stream_cap_safe

        policy = RoutingPolicyV2.model_validate(config["routing_policy_v2"], strict=True)
        if not dry_run:
            policy_store.lock_fleet_quota(db)
        validate_fleet_stream_cap_safe(
            db, origin_proxy=policy.deployment.proxy, origin_env=policy.deployment.environment,
        )
        names = config.get("routing_account_names", {})
        if not isinstance(names, dict):
            raise ValueError("Invalid routing_account_names")
        _map_policy_accounts(db, policy, names, warnings)
        compile_routing_policy_v2(policy)
        diff["routing_policy_v2"]["update"] = 1
    if not dry_run and (updates or policy):
        lifecycle.ensure_write_transaction(db)
    if updates:
        row = get_or_create_dl302_setting(db)
        kv = parse_dl302_config_kv(row.config_kv)
        changes = {k: v for k, v in updates.items() if kv.get(k) != v}
        if changes:
            diff["dl302_settings"]["unchanged"] = 0
            diff["dl302_settings"]["update"] += len(changes)
            if not dry_run:
                row.config_kv = serialize_dl302_config_kv({**kv, **changes})
                db.flush()
                lifecycle.publish_after_commit(db)
    if policy and not dry_run:
        from app.models.drive_account import DriveAccount
        from app.services.routing_orchestration import _load_raw_account_config_dict

        current = policy_store.latest(db, lock=True) or policy_store.ensure_policy_v2_initialized(db)
        policy_store.save_policy_v2(db, policy, expected_revision=current.revision)
        ap_account_ids = {
            int(node.account_id)
            for node in policy.account_topology
            if getattr(node, "always_proxy", False) is True
        }
        if ap_account_ids:
            for acc in db.scalars(select(DriveAccount).where(DriveAccount.id.in_(ap_account_ids))):
                cfg = _load_raw_account_config_dict(acc)
                if cfg.get("always_proxy") is not True:
                    cfg["always_proxy"] = True
                    acc.config_json = json.dumps(cfg, ensure_ascii=False)
            db.flush()
        lifecycle.publish_after_commit(db)
    return warnings
