"""v3.3.0-beta.10: 多账号分流与防风控纯只读仿真预演服务（零云盘请求、零 DB 写入）。"""

from __future__ import annotations

from datetime import datetime, timezone
from . import playback_sync
import ipaddress
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.routing_v2_contracts import RoutingPolicyV2, resolve_effective_drive_route_strategy
from app.core.playback_contract import (
    DL2_DRIVE_TYPE_TO_KEY,
    DRIVE_RISK_PRIORITY,
    HIGH_RISK_OFFLOAD_SOURCE_DRIVES,
)
from app.models.dl302_setting import DL302Setting
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_replica import MediaReplica, compute_origin_path_hash, normalize_replica_rel_path
from app.services import routing_orchestration
from app.services.dl302_settings import parse_dl302_config_kv

logger = logging.getLogger(__name__)

_DRIVE_KEY_TO_TYPE = {v: k for k, v in DL2_DRIVE_TYPE_TO_KEY.items()}


def _normalize_drive_type(raw: str) -> str:
    s = str(raw or "").strip().lower()
    return _DRIVE_KEY_TO_TYPE.get(s, s)


def _is_ip_intranet(ip_str: str, intranet_cidrs: list[str]) -> bool:
    raw = str(ip_str or "").strip()
    if not raw:
        return False
    try:
        ip_obj = ipaddress.ip_address(raw.split("%", 1)[0])
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
    except ValueError as exc:
        logger.debug("routing_simulator invalid ip=%r err=%s", raw, exc)
        return False
    for cidr in intranet_cidrs:
        try:
            if ip_obj in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError as exc:
            logger.debug("routing_simulator invalid cidr=%r err=%s", cidr, exc)
    return False


def _merge_draft_state(
    state: dict[str, Any],
    *,
    draft_global_policy: dict[str, Any] | None,
    draft_accounts: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    gp = dict(state["global_policy"])
    if isinstance(draft_global_policy, dict):
        for k in (
            "route_strategy",
            "default_master_policy",
            "cross_drive_offload_mode",
            "strict_lease_max_ips",
            "strict_lease_hold_sec",
            "sticky_scope",
            "prefer_cached_account",
        ):
            if k in draft_global_policy and draft_global_policy[k] is not None:
                gp[k] = draft_global_policy[k]

    patch_by_id: dict[int, dict[str, Any]] = {}
    for item in draft_accounts or []:
        if isinstance(item, dict):
            aid = int(item.get("account_id") or item.get("id") or 0)
            if aid > 0:
                patch_by_id[aid] = item

    dmp = str(gp.get("default_master_policy") or "master_fallback_only").strip().lower()
    merged_accounts: list[dict[str, Any]] = []
    for row in state["accounts"]:
        acc = dict(row)
        patch = patch_by_id.get(int(acc["id"]))
        if patch:
            if "priority" in patch and patch["priority"] is not None:
                acc["priority"] = int(patch["priority"])
            if "dl2_weight" in patch and patch["dl2_weight"] is not None:
                acc["dl2_weight"] = int(patch["dl2_weight"])
            if "master_playback_policy" in patch and patch["master_playback_policy"] is not None:
                acc["draft_master"] = True
                acc["master_playback_policy"] = str(patch["master_playback_policy"]).strip().lower()
            if "strict_lease_max_ips" in patch:
                acc["draft_egress"] = True
                sv = patch["strict_lease_max_ips"]
                acc["strict_lease_max_ips"] = None if sv is None or str(sv).strip() == "" or int(sv) < 0 else int(sv)
            if "ip_switch_cooldown_sec" in patch and patch["ip_switch_cooldown_sec"] is not None:
                acc["ip_switch_cooldown_sec"] = max(0, int(patch["ip_switch_cooldown_sec"]))
            if "always_proxy" in patch and isinstance(patch["always_proxy"], bool):
                acc["always_proxy"] = patch["always_proxy"]
        mp = str(acc.get("master_playback_policy") or "inherit").strip().lower()
        acc["effective_master_policy"] = dmp if mp == "inherit" else mp
        merged_accounts.append(acc)
    return gp, merged_accounts


def _account_eff_limits(acc: dict[str, Any], global_max_ips: int) -> tuple[int, int]:
    ov = acc.get("strict_lease_max_ips")
    eff_max = max(0, min(100, int(ov))) if ov is not None else max(0, min(100, int(global_max_ips or 0)))
    eff_cd = max(0, min(86400, int(acc.get("ip_switch_cooldown_sec") or 0)))
    return eff_max, eff_cd


def _load_sample_path_hints(
    db: Session,
    *,
    drive_type: str,
    sample_path: str,
    all_accounts: list[dict[str, Any]],
) -> tuple[set[int], set[int]]:
    norm = normalize_replica_rel_path(sample_path)
    if not norm:
        return set(), set()
    full_norm = "/" + norm
    path_hash = compute_origin_path_hash(norm)
    same_drive_ids = {int(a["id"]) for a in all_accounts if a["drive_type"] == drive_type and a["enabled"]}
    lsdir_hits: set[int] = set()
    if same_drive_ids:
        rows = db.execute(
            select(DriveAccountLsdirCache.account_id)
            .where(
                DriveAccountLsdirCache.account_id.in_(same_drive_ids),
                DriveAccountLsdirCache.full_path == full_norm,
                DriveAccountLsdirCache.is_dir.is_(False),
            )
            .distinct()
        ).all()
        lsdir_hits = {int(r[0]) for r in rows}
    replica_rows = db.execute(
        select(MediaReplica.replica_account_id)
        .where(
            MediaReplica.state == "active",
            MediaReplica.origin_drive_type == drive_type,
            MediaReplica.origin_path_hash == path_hash,
        )
        .distinct()
    ).all()
    return lsdir_hits, {int(r[0]) for r in replica_rows}


def _simulate_single_ip(
    ip: str,
    idx: int,
    ctx: dict[str, Any],
) -> dict[str, Any]:
    in_lan = bool(ctx["is_intranet"]) if ctx["is_intranet"] is not None else _is_ip_intranet(ip, ctx["intranet_cidrs"])
    steps: list[str] = [f"访客 IP {ip} 识别为{'内网' if in_lan else '外网'}请求"]
    if ctx["blocked_masters"]:
        steps.append(f"主号「{'、'.join(m['name'] for m in ctx['blocked_masters'])}」设为纯存储禁播，已从直连池硬隔离")

    chosen: dict[str, Any] | None = None
    decision = "blocked_503"
    pool_tier = "none"
    preview_pool = ctx["preview_pool"]
    ordered, reasons, last_reason = preview_pool.order(ctx, ip)
    admit_kw = {"ip": ip, "ctx": ctx}
    offload_mode = ctx["offload_mode"]
    if ctx["drive_key"] in HIGH_RISK_OFFLOAD_SOURCE_DRIVES and (offload_mode == "always" or (offload_mode == "wan_only" and not in_lan)):
        lower_risk = [c for c in ctx["cross_candidates"] if c["_risk"] < ctx["src_risk"]]
        if lower_risk:
            steps.append(f"命中高风控盘跨盘卸载（模式={offload_mode}），优先尝试低风控盘副本")
            for cand in lower_risk:
                ok, note = preview_pool.virtual_lease(cand, **admit_kw)
                if ok:
                    chosen, decision, pool_tier = cand, "cross_drive_offload", "cross_drive_replica"
                    steps.append(f"命中跨盘低风控账号「{cand['name']}」（{cand['drive_type']}）：{note}")
                    break
                steps.append(f"跳过跨盘账号「{cand['name']}」：{note}")
        else:
            steps.append(f"跨盘卸载已开启（{offload_mode}），但当前无可用低风控盘活跃副本或灾备盘，回落本盘分流")

    if chosen is None:
        for cand in ordered:
            ok, note = preview_pool.virtual_lease(cand, **admit_kw)
            if ok:
                chosen, decision = cand, "redirect_302"
                pool_tier = cand["account_role"]
                steps.append(f"命中本盘「{cand['name']}」，通过并发和出口检查")
                break
            reasons[cand["id"]] = last_reason = note
            steps.append(f"跳过本盘「{cand['name']}」，出口保护生效")

    if chosen is None and ctx["cross_candidates"]:
        steps.append("本盘可用账号均受限或已隔离，尝试跨盘 CAS / 副本容灾接管")
        for cand in ctx["cross_candidates"]:
            ok, note = preview_pool.virtual_lease(cand, **admit_kw)
            if ok:
                chosen, decision, pool_tier = cand, "cross_drive_offload", "cross_drive_replica"
                steps.append(f"跨盘容灾接管成功：「{cand['name']}」（{cand['drive_type']}），{note}")
                break
            steps.append(f"跨盘容灾「{cand['name']}」受限：{note}")

    if chosen is not None and chosen.get("always_proxy"):
        dep = ctx["snapshot"].deployment
        can_proxy = (
            dep.environment in {"home_nas", "cloud_vps_proxy"}
            and chosen["drive_type"] in dep.proxy.enabled_drives
            and dep.proxy.max_streams > 0
            and dep.proxy.max_mbps > 0
        )
        if can_proxy:
            decision = "proxy_always"
            steps.append(
                f"账号「{chosen['name']}」已开启始终走服务器中转，所有播放收敛至当前服务器单一固定出口 IP（禁止直连 302）"
            )
        else:
            reasons[chosen["id"]] = last_reason = "always_proxy_unavailable"
            steps.append(
                f"账号「{chosen['name']}」已开启始终走服务器中转，但当前服务器未开启中转、该网盘未在中转白名单内或中转预算为 0，已直接拒绝播放（不再改用直连 302）"
            )
            chosen, decision, pool_tier = None, "blocked_503", "blocked"
    elif chosen is None:
        decision, pool_tier = "blocked_503", "blocked"
        steps.append("全部候选账号已达并发上限/冷却中或主号纯存储无替身，返回 503 严格防风控拦截（保护既有在线观众不断播）")

    return {
        "client_ip": ip,
        "network_zone": "intranet" if in_lan else "wan",
        "decision": decision,
        "selected_account_id": int(chosen["id"]) if chosen else None,
        "selected_account_name": str(chosen["name"]) if chosen else None,
        "selected_drive_type": str(chosen["drive_type"]) if chosen else None,
        "selected_role": str(chosen["account_role"]) if chosen else None,
        "pool_tier": pool_tier,
        "reason_steps": steps,
        "reason_code": reasons.get(chosen["id"], "healthy") if chosen else last_reason,
        "candidate_reasons": reasons,
        "preview_limitations": ["live_stream_unavailable", "signed_link_cache_unavailable",
                                "upstream_not_contacted", "remote_admission_unavailable"],
    }


def simulate_routing_decisions(
    db: Session,
    *,
    drive_type: str,
    client_ips: list[str],
    is_intranet: bool | None = None,
    sample_path: str = "",
    policy_v2: RoutingPolicyV2 | dict | None = None,
    draft_global_policy: dict[str, Any] | None = None,
    draft_accounts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """只读推演 1–5 个模拟观众 IP 的路由、跨盘卸载与风控租约结果（零云盘请求、零 DB 写入）。"""
    norm_dt = _normalize_drive_type(drive_type)
    if not norm_dt:
        raise bad_request("ROUTING_PARAM_INVALID", "请先选择要预演的网盘类型")
    clean_ips = [str(ip or "").strip() for ip in (client_ips or []) if str(ip or "").strip()][:5]
    if not clean_ips:
        raise bad_request("ROUTING_PARAM_INVALID", "请至少填入 1 个模拟观众 IP")
    preview_pool = playback_sync.routing_preview_pool()
    clean_ips = [preview_pool.clean_ip(ip) for ip in clean_ips]

    setting_row = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    kv_map = parse_dl302_config_kv(setting_row.config_kv if setting_row else "")
    intranet_cidrs = routing_orchestration._parse_intranet_cidrs(kv_map)
    snapshot, state, router = preview_pool.inputs(db, routing_orchestration._extract_routing_policy_from_kv(kv_map))
    gp, accounts = _merge_draft_state(state, draft_global_policy=draft_global_policy, draft_accounts=draft_accounts)

    drive_key = DL2_DRIVE_TYPE_TO_KEY.get(norm_dt, norm_dt)
    strategy = str(gp.get("route_strategy") or "priority").strip().lower()
    offload_mode = str(gp.get("cross_drive_offload_mode") or "off").strip().lower()
    global_max_ips = int(gp.get("strict_lease_max_ips") or 0)
    lic = preview_pool.hook.get_playback_license_policy(db)
    draft = RoutingPolicyV2.model_validate(policy_v2) if policy_v2 is not None else None
    policy = draft if draft and "drive_packs" in draft.model_fields_set else snapshot
    strategy = resolve_effective_drive_route_strategy(drive_key, strategy, policy)
    strategy = preview_pool.hook.effective_route_strategy_for_license(strategy, effective_policy=lic)
    snap = snapshot.model_dump(mode="json")
    nodes = {node["account_id"]: node for node in snap["account_topology"]}
    for acc in accounts:
        node = nodes.get(acc["id"])
        if node:
            eff = snap["effective_accounts"][str(acc["id"])]
            acc["enabled"] = acc["enabled"] and eff["enabled"]
            if node["role"] == "storage":
                acc["account_role"] = "master"
                if not acc.get("draft_master"):
                    acc["effective_master_policy"] = "master_storage_only"
            if eff["max_egress"] and not acc.get("draft_egress"):
                acc["strict_lease_max_ips"] = eff["max_egress"]

    lsdir_hits, path_replica_hits = _load_sample_path_hints(db, drive_type=norm_dt, sample_path=sample_path, all_accounts=accounts)
    from app.services.routing_v2.content_equivalence import verified_candidates
    cross_replica_target_ids = {a.id for _, a, *_ in verified_candidates(db, drive_key, sample_path)} if sample_path else set()
    active, history = {}, {}
    for a in accounts:
        if not a["enabled"]:
            continue
        key = a["physical_uid"]
        for target, source in ((active, "active_leases"), (history, "cooldown_leases")):
            target.setdefault(key, set()).update(
                preview_pool.viewer_ip(snapshot, item["client_ip"], {"intranet_cidrs": intranet_cidrs})
                for item in a[source] if item["client_ip"])
    blocked_masters = [a for a in accounts if a["drive_type"] == norm_dt and
                       a["effective_master_policy"] == "master_storage_only"]

    cross_candidates: list[dict[str, Any]] = []
    for a in accounts:
        if not a["enabled"] or a["drive_type"] == norm_dt:
            continue
        if a["account_role"] == "master" and a["effective_master_policy"] == "master_storage_only":
            continue
        aid = int(a["id"])
        has_path_rep = aid in path_replica_hits
        if aid in cross_replica_target_ids:
            a_key = DL2_DRIVE_TYPE_TO_KEY.get(a["drive_type"], a["drive_type"])
            cross_candidates.append({**a, "_risk": int(DRIVE_RISK_PRIORITY.get(a_key, 70)), "_has_path_rep": has_path_rep})
    cross_candidates.sort(key=lambda x: (0 if x["_has_path_rep"] else 1, x["_risk"], int(x.get("priority") or 0), int(x["id"])))

    ctx = {
        "is_intranet": is_intranet,
        "intranet_cidrs": intranet_cidrs,
        "drive_key": drive_key,
        "src_risk": int(DRIVE_RISK_PRIORITY.get(drive_key, 70)),
        "strategy": strategy,
        "offload_mode": offload_mode,
        "global_max_ips": global_max_ips,
        "sample_path": normalize_replica_rel_path(sample_path),
        "lsdir_hits": lsdir_hits,
        "blocked_masters": blocked_masters, "cross_candidates": cross_candidates,
        "preview_pool": preview_pool, "db": db, "gp": gp, "snapshot": snapshot, "router": router, "license": lic,
        "accounts": accounts, "norm_dt": norm_dt, "active": active, "history": history,
    }
    # The preview models verified viewers at the origin. Match the live ledger probe and virtual lease.
    trust = preview_pool.hook.egress_trust.set("direct_verified")
    try:
        results = [_simulate_single_ip(ip, idx, ctx) for idx, ip in enumerate(clean_ips)]
    finally:
        preview_pool.hook.egress_trust.reset(trust)
    return {
        "ok": True,
        "drive_type": norm_dt,
        "route_strategy": strategy,
        "cross_drive_offload_mode": offload_mode,
        "strict_lease_max_ips": global_max_ips,
        "strict_lease_proxy_fallback": False,
        "sample_path": ctx["sample_path"],
        "sample_path_lsdir_matches": len(lsdir_hits),
        "sample_path_replica_matches": len(path_replica_hits),
        "simulated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "results": results,
    }
