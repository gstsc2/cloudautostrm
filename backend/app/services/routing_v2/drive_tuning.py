"""Drive-level playback evidence and revision-checked, opt-in changes."""
from collections import Counter, defaultdict
from contextlib import suppress
from ipaddress import ip_address, ip_network
from math import ceil
import re

from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.core.errors import bad_request
from .outcome_sessions import sessions
from app.core.routing_v2_contracts import PROVIDER_CAPABILITIES
from app.models import DriveAccount, PlaybackRecord
from app.services import core_client, dl302_settings as settings, routing_orchestration
from app.services.playback_records import playback_request_drive, playback_request_window
from . import policy_store

ORDER = ("115", "quark", "123pan")
LIMIT = 20_000
SETTINGS = {"set_quark_tv_api": {"quark_download_api": "tv"},
            "set_pan123_auto_50006": {"pan123_ephemeral_play_mode": "auto_on_50006"}}


def _lan(ip, networks):
    with suppress(ValueError):
        address = ip_address(ip)
        address = getattr(address, "ipv4_mapped", None) or address
        return address.is_private and not address.is_loopback and any(address in network for network in networks)
    return False


def _metrics(rows, networks):
    counts, errors, times = Counter(), Counter(), []
    for row in rows:
        status = row.status_code
        reason = row.resolve_reason or ""
        detail = row.error_reason or reason or f"HTTP {status}"
        text = (reason + " " + detail).lower()
        reject = any(k in text for k in ("admission_denied", "directplaybackunavailable", "recent_ip_history",
            "storage_master_blocked", "policy_reject", "跨 ip 保护窗", "纯存储禁播", "cold_miss",
            "max_egress_reached", "account_frozen", "risk_freeze", "egress_capacity", "master_playback_blocked", "主号仅存储", "主号已设为仅存储"))
        timeout = status in (408, 504) or any(k in text for k in ("timeout", "timed out", "超时", "deadline exceeded"))
        upstream = not reject and (reason == "upstream_error" or row.error_stage == "upstream" or
            status in (403, 429, 502, 504) or "50006" in text or "rate limit" in text)
        confirmed = 200 <= status < 300 and (reason == "playback_confirmed" or (
            bool(row.resolve_ok) and row.stream_ms > 0 and reason not in {"playback_unknown", "client_aborted",
            "playback_failed", "upstream_error", "redirect_issued", "admission_denied"}))
        delivery = confirmed or status in (302, 307) or reason in ("link_resolved", "redirect_issued")
        counts["link_delivery"] += delivery
        counts["confirmed_playback"] += confirmed
        counts["unknown"] += not confirmed and (delivery or reason == "playback_unknown")
        counts["policy_reject"] += reject
        counts["upstream_error"] += upstream
        counts["timeout"] += timeout
        counts["history"] += "recent_ip_history" in text or "跨 ip 保护窗" in text
        cold = bool(re.search(r"(?<![a-z0-9_])cold_miss(?![a-z0-9_])", text))
        risk = bool(re.search(r"""(?:^|[\s:="'])50006(?=$|[\s,):}"'])""", text))
        if cold and reject and status >= 400 and row.seed_source_account:
            counts["cold", row.seed_source_account] += 1
        if risk and upstream and (status >= 400 or reason == "upstream_error"):
            counts["50006"] += 1
        counts["lan"] += _lan(row.client_ip, networks)
        if reject or upstream or timeout or status >= 400 or reason == "playback_failed":
            category = ("cold_miss" if cold else "risk_50006" if risk else "timeout" if timeout
                        else "admission_denied" if reject else "upstream_error" if upstream else "playback_failed")
            errors[category] += 1
        times.append(row.resolve_ms)
    times.sort()
    n = len(rows)
    rates = {key + "_rate": counts[key] / n if n else None for key in (
        "link_delivery", "confirmed_playback", "unknown", "policy_reject", "upstream_error", "timeout")}
    return counts, dict(**rates, total_requests=n, sample_sufficient=n >= 5,
        avg_resolve_ms=round(sum(times) / n, 1) if n else None, p95_resolve_ms=times[ceil(n * .95) - 1] if n else None,
        top_errors=[{"reason": reason, "count": count} for reason, count in errors.most_common(3)])


def _suggestions(drive, hours, counts, metrics, policy, kv, active, names):
    suggestions = []
    n = metrics["total_requests"]
    if n < 5:
        return suggestions
    dep = policy.deployment
    cloud = dep.environment == "cloud_vps"
    nodes = [a for a in policy.account_topology if a.drive_type == drive and a.enabled and active.get(a.account_id) == drive]

    def add(key, title, reason, action="guidance", payload=None, severity="medium"):
        can_apply = action != "guidance" and bool(nodes)
        suggestions.append(dict(id=f"{hours}:{drive}:{key}", drive_type=drive, severity=severity, title=title,
            reason=reason, action_label="一键应用此建议" if can_apply else "操作提示", action_type=action,
            action_payload=payload or SETTINGS.get(action, {}), can_apply=can_apply))

    if drive == "115":
        if metrics["policy_reject_rate"] >= .15 or counts["history"] >= 2:
            evidence = f"{n} 次请求中有 {counts['policy_reject']} 次被拦截。"
            if cloud and (counts["lan"] or not any(a.role == "playback" and a.sources for a in nodes)):
                add("accounts", "检查家庭网络或增加播放子号", evidence +
                    "云服务器禁止中转。如确实部署在家中，可在工作台选择「家里的 NAS」并确认共用出口。")
            if dep.environment == "home_nas" and counts["lan"] and not dep.verified_home_egress:
                add("home", "确认家中设备共用同一公网 IP 后合并计数", evidence +
                    f"检测到 {counts['lan']} 次内网请求。仅在确认共用出口时应用。",
                    "enable_home_nas_coalescing", {"verified_home_egress": True})
        for node in nodes:
            cold = counts["cold", names.get(node.account_id)]
            if cold >= 2 and node.role == "storage" and not node.cold_miss_master_temp_allow:
                add(f"cold-{node.account_id}", f"允许主号 #{node.account_id} 临时播放缺少副本的影片",
                    f"该账号有 {cold} 次缺片拦截。开启后请执行一批 P1 铺片任务。",
                    "enable_cold_miss_temp_allow", {"account_id": node.account_id}, "high")
        if metrics["upstream_error_rate"] >= .20:
            add("login", "检查 115 登录状态", f"网盘异常 {counts['upstream_error']} 次，请检查 Cookie 或开放平台授权。")
    if drive == "quark":
        if cloud and counts["policy_reject"] >= 2:
            tv = kv.get(settings.DL302_QUARK_DOWNLOAD_API_KEY) == "tv"
            add("tv", "使用夸克电视端接口直连" if not tv else "检查播放器直连能力",
                f"云服务器禁止中转，已拦截 {counts['policy_reject']} 次。浏览器确需中转时，请手动选择限额中转并设置带宽与并发。",
                "guidance" if tv else "set_quark_tv_api")
        if metrics["timeout_rate"] >= .15 or metrics["p95_resolve_ms"] >= 3500:
            add("latency", "优先使用电视端接口", f"超时 {counts['timeout']} 次，P95 为 {metrics['p95_resolve_ms']} 毫秒。请缩短旧链接缓存时间并检查中转延迟。")
    if drive == "123pan":
        if counts["50006"] / n >= .15:
            auto = kv.get(settings.DL302_PAN123_EPHEMERAL_PLAY_MODE_KEY, "off") in {"auto_on_50006", "always"}
            add("50006", "遇到 50006 时自动创建临时副本" if not auto else "分散播放请求",
                f"出现 50006 错误 {counts['50006']} 次。建议增加子号或按比例轮流使用子号。",
                "guidance" if auto else "set_pan123_auto_50006")
        if metrics["timeout_rate"] >= .10 or metrics["p95_resolve_ms"] >= 3000:
            add("seed", "提前给子号铺热门影片", f"超时 {counts['timeout']} 次，P95 为 {metrics['p95_resolve_ms']} 毫秒。")
    return suggestions


def build_drive_tuning_report(db, *, hours: int = 24):
    if hours not in (24, 168):
        raise bad_request("VALIDATION_ERROR", "请使用 24 或 168 小时")
    policy = policy_store.load_policy_v2(db)
    row = settings.get_dl302_setting_readonly(db)
    kv = settings.parse_dl302_config_kv(row.config_kv if row else "")
    active = dict(db.execute(select(DriveAccount.id, DriveAccount.drive_type).where(DriveAccount.enabled.is_(True))).all())
    names = dict(db.execute(select(DriveAccount.id, DriveAccount.name)).all())
    networks = []
    for cidr in settings.parse_intranet_cidrs(kv.get(settings.DL302_INTRANET_CIDRS_KEY)):
        with suppress(ValueError):
            networks.append(ip_network(cidr, strict=False))
    groups = defaultdict(list)
    window = PlaybackRecord.created_at.between(*playback_request_window(hours))
    columns = load_only(PlaybackRecord.route, PlaybackRecord.method, PlaybackRecord.file_path, PlaybackRecord.created_at,
        PlaybackRecord.seed_source_account, PlaybackRecord.seed_source_drive, PlaybackRecord.status_code,
        PlaybackRecord.resolve_reason, PlaybackRecord.error_reason, PlaybackRecord.error_stage, PlaybackRecord.resolve_ok,
        PlaybackRecord.stream_ms, PlaybackRecord.resolve_ms, PlaybackRecord.client_ip)
    records = db.scalars(select(PlaybackRecord).options(columns).where(window).order_by(
        PlaybackRecord.created_at.desc(), PlaybackRecord.id.desc()).limit(LIMIT + 1)).all()
    truncated = len(records) > LIMIT
    by_drive = Counter()
    if hours == 24:
        # 仅调优证据限量。超过上限时流式读取两列，避免将所有记录加载为 ORM 对象。
        requests = records
        if truncated:
            requests = db.execute(
                select(PlaybackRecord.seed_source_drive, PlaybackRecord.route)
                .where(window).execution_options(yield_per=1000)
            )
        by_drive.update(playback_request_drive(r.seed_source_drive, r.route) for r in requests)
    for record in sessions(records[:LIMIT]):
        drive = playback_request_drive(record.seed_source_drive, record.route)
        if drive != "unknown" or hours == 24:
            groups[drive].append(record)
    drives = (set(active.values()) & PROVIDER_CAPABILITIES.keys()) | groups.keys() | by_drive.keys()
    cards, suggestions = [], []
    for drive in sorted(drives, key=lambda d: (ORDER.index(d) if d in ORDER else len(ORDER), d)):
        counts, metrics = _metrics(groups[drive], networks)
        n = metrics["total_requests"]
        actions = _suggestions(drive, hours, counts, metrics, policy, kv, active, names)
        suggestions.extend(actions)
        message = "" if n >= 5 else f"近 {hours} 小时样本仅 {n} 次，建议正常使用积累更多真实播放日志后再做自动调优"
        cards.append(dict(drive_type=drive, **metrics, message=message, suggestions=actions))
    report = dict(hours=hours, revision=policy.revision, routing_revision=routing_orchestration.compute_routing_revision_for_db(db),
                  truncated=truncated, drives=cards, suggestions=suggestions)
    if hours == 24:
        report.update(total_requests=by_drive.total(), by_drive=dict(by_drive))
    return report


def build_drive_tuning_response(db, *, hours: int):
    """工作台显示原始请求数，分析指标与调优建议仍使用去重后的会话样本。"""
    report = build_drive_tuning_report(db, hours=hours)
    if hours == 24:
        for card in report["drives"]:
            card["session_count"] = card["total_requests"]
            card["total_requests"] = report["by_drive"].get(card["drive_type"], 0)
    return report


def apply_drive_tuning_suggestion(db, *, suggestion_id: str, expected_revision: int, expected_routing_revision=None):
    from .workbench import lock_topology, validate_final

    row = lock_topology(db, expected_routing_revision, expected_revision)
    saved = policy_store.policy_for_row(db, row)
    policy = saved.model_copy(deep=True)
    hours = 168 if suggestion_id.startswith("168:") else 24
    report = build_drive_tuning_report(db, hours=hours)
    item = next((s for s in report["suggestions"] if s["id"] == suggestion_id and s["can_apply"]), None)
    if not item:
        raise bad_request("VALIDATION_ERROR", "建议已失效，请刷新分析")
    action = item["action_type"]
    if action == "enable_cold_miss_temp_allow":
        node = next(a for a in policy.account_topology if a.account_id == item["action_payload"]["account_id"])
        node.cold_miss_master_temp_allow = True
    elif action == "enable_home_nas_coalescing" and policy.deployment.environment == "home_nas":
        policy.deployment.verified_home_egress = True
    elif action in SETTINGS:
        settings.update_dl302_setting(db, payload=SETTINGS[action])
    else:
        raise bad_request("VALIDATION_ERROR", "该建议需要手动确认")
    db.flush()
    validate_final(db, policy, previous=saved)
    policy_store.save_policy_v2(db, policy, expected_revision=expected_revision)
    db.commit()
    core_client.invalidate_local_routing_policy_cache()
    core_client.push_runtime_snapshot_best_effort(db=db)
    return dict(workbench=routing_orchestration.get_routing_workbench_state(db),
                tuning=build_drive_tuning_response(db, hours=hours))
