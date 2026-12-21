"""健康检查与依赖连通性探针服务（供 `/api/health` 与 `/api/health/probes` 调用）。"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import math
import os
import time
from typing import Any, Callable

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.crypto import verify_encrypted_secret
from app.core.net_safety import mask_secrets
from app.core.outbound import load_outbound_proxy_config
from app.core.playback_contract import DL2_DRIVE_SPECS
from app.core.version import APP_VERSION
from app.db.session import healthcheck_sql
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.tmdb_setting import TMDBSetting
from app.services import core_client, tmdb_settings as tmdb_settings_service
from app.services.monitor_organize import ai_provider
from app.services.outbound_probe_coordinator import outbound_probe_coordinator

logger = logging.getLogger(__name__)


def ping_database(db: Session) -> tuple[bool, int, str]:
    t0 = time.monotonic()
    try:
        db.execute(text(healthcheck_sql()))
        return True, int((time.monotonic() - t0) * 1000), "连接正常"
    except Exception as exc:
        logger.debug("health db ping failed: %s", exc)
        return False, int((time.monotonic() - t0) * 1000), str(exc)[:120]


def dataplane_readiness(db: Session, *, db_connected: bool) -> dict[str, Any]:
    state = dict(dataplane_ready=False, snapshot_initialized=False, policy_synced=False,
                 snapshot_age_sec=None, snapshot_error="")
    if not os.getenv("DATAPLANE_UDS_ADDR", "").strip():
        return {**state, "dataplane_ready": None}
    if not core_client.is_local_core_available():
        return {**state, "snapshot_error": "dataplane_unavailable"}
    from app.services.playback_sync import probe_playback_process
    try:
        probe = probe_playback_process(timeout=1.0)
    except Exception as exc:
        logger.debug("Playback probe unavailable: %s", type(exc).__name__)
        return {**state, "snapshot_error": "dataplane_unavailable"}
    metrics = (probe.get("data") or probe) if isinstance(probe, dict) else {}
    if not isinstance(metrics, dict):
        return {**state, "snapshot_error": "dataplane_unavailable"}
    state.update(snapshot_initialized=metrics.get("snapshot_initialized") is True,
                 snapshot_age_sec=metrics.get("snapshot_age_sec"))
    if not metrics.get("ok"):
        return {**state, "snapshot_error": metrics.get("error") or "dataplane_unavailable"}
    if not db_connected:
        return {**state, "snapshot_error": "database_unavailable"}
    synced = playback_policy_synced(db, metrics)
    return {**state, "policy_synced": synced, "dataplane_ready": synced,
            "snapshot_error": "" if synced else "policy_mismatch"}


def playback_policy_synced(db, metrics):
    from app.services.routing_v2 import policy_store
    from app.services.playback_sync import runtime_generation

    try:
        live = metrics.get("routing_policy") or {}
        admission = metrics.get("admission") or {}
        current = runtime_generation()
        row = policy_store.latest(db)
        return bool(row and metrics.get("ok") is True and metrics.get("snapshot_initialized") is True
                    and metrics.get("snapshot_fresh") is True and not metrics.get("snapshot_error")
                    and metrics.get("auth_valid_until_unix", 0) > time.time()
                    and 0 <= metrics.get("snapshot_age_sec", -1) <= 60
                    and current["config_hash"] and all(metrics.get(k) == v for k, v in current.items())
                    and admission.get("ready") is True and admission.get("authority_epoch") == row.authority_epoch
                    and live.get("policy_revision") == row.revision and live.get("checksum") == row.checksum
                    and live.get("effective_policy_digest") == policy_store.compute_effective_policy_digest(
                        row, policy_store.compiled(db, row)))
    except Exception as exc:
        logger.debug("readiness policy lookup failed: %s", exc)
        return False


def _probe_dl302_engine() -> dict[str, Any]:
    t_dl = time.monotonic()
    try:
        from app.services.playback_sync import probe_playback_process

        core_mode = core_client.get_core_mode()
        if core_mode == "absent":
            dl_ok = False
            dl_msg = "核心边车未安装/未启用（CORE_ENGINE_UNAVAILABLE）：请挂载 cloudautostrm-core 或配置 CORE_BASE_URL"
        else:
            dl2_on = core_client.is_dl2_enabled_runtime()
            drive_cnt = len(DL2_DRIVE_SPECS)
            cas_stats = core_client.get_cas_engine_stats()
            cas_ok = bool(cas_stats.get("native_enabled"))
            if core_mode == "external":
                pb_probe = core_client.probe_core_health(timeout=2.0)
                pb_data = pb_probe.get("data") if isinstance(pb_probe.get("data"), dict) else {}
                pb_ok = bool(pb_probe.get("ok"))
                pb_reachable = bool(pb_probe.get("reachable", pb_ok or bool(pb_data)))
                rp_status = pb_data.get("reverse_proxy") if isinstance(pb_data.get("reverse_proxy"), dict) else {}
                mode_tag = f"外部核心边车 ({pb_probe.get('latency_ms', 0)}ms)"
            else:
                pb_probe = probe_playback_process(timeout=2.0)
                pb_data = pb_probe.get("data") if isinstance(pb_probe.get("data"), dict) else {}
                pb_ok = bool(pb_probe.get("ok"))
                pb_reachable = bool(pb_probe.get("reachable", pb_ok))
                rp_status = (
                    pb_data.get("reverse_proxy")
                    if isinstance(pb_data.get("reverse_proxy"), dict)
                    else core_client.get_reverse_proxy_status()
                )
                mode_tag = (
                    f"Go 原生数据面 ({pb_probe.get('latency_ms', 0)}ms)"
                    if str(pb_probe.get("mode") or "") == "go_dataplane"
                    else "单控制面（未配 Go 数据面地址）"
                )
            rp_listeners = rp_status.get("listeners") or []
            rp_listening_cnt = sum(1 for item in rp_listeners if bool(item.get("listening")))
            rp_failed_targets = rp_status.get("failed_targets") if isinstance(rp_status.get("failed_targets"), list) else []
            rp_configured_cnt = int(rp_status.get("configured_count") or 0)
            rp_active_cnt = int(rp_status.get("active_count") if rp_status.get("active_count") is not None else rp_listening_cnt)
            rp_expected_cnt = max(rp_configured_cnt, len(rp_listeners) + len(rp_failed_targets))
            rp_enabled = bool(rp_status.get("enabled")) or rp_configured_cnt > 0 or bool(rp_failed_targets)
            rp_err = str(rp_status.get("last_error") or "").strip()
            if not rp_err and rp_failed_targets:
                first_fail = rp_failed_targets[0] if isinstance(rp_failed_targets[0], dict) else {}
                rp_err = str(first_fail.get("error") or first_fail.get("listen_addr") or "bind_failed").strip()
            rp_ok = (not rp_enabled) or (
                (not rp_err)
                and (not rp_failed_targets)
                and (rp_expected_cnt == 0 or rp_active_cnt >= rp_expected_cnt)
            )
            if rp_enabled:
                rp_note = (
                    f"可选反代异常（监听 {rp_active_cnt}/{rp_expected_cnt} 端口：{rp_err[:80]}）"
                    if not rp_ok
                    else f"可选反代监听 {rp_active_cnt}/{rp_expected_cnt or len(rp_listeners)} 端口"
                )
            else:
                rp_note = "可选反代关闭"
            dl_ok = bool(dl2_on and cas_ok and rp_ok and pb_ok)
            if not pb_reachable:
                dl_msg = f"Go 数据面不可达（{pb_probe.get('error') or 'unreachable'}）· 自研 CAS={'开启' if cas_ok else '关闭'}"
            elif not pb_ok:
                dl_msg = f"Go 数据面异常（{rp_note if not rp_ok else (pb_probe.get('error') or 'unhealthy')}）· 自研 CAS={'开启' if cas_ok else '关闭'}"
            else:
                dl_msg = (
                    f"Go 数据面 /dl2/ 已就绪（{drive_cnt} 盘 · {mode_tag}）· 自研 CAS 正常 · {rp_note}"
                    if dl_ok
                    else f"/dl2/={'开启' if dl2_on else '已关闭(DL2_ENABLED=0)'} · 自研 CAS={'开启' if cas_ok else '关闭'} · {rp_note}"
                )
    except Exception as exc:
        dl_ok = False
        dl_msg = f"自研 302/CAS 探针异常：{str(exc)[:100]}"
    return {
        "key": "dl302",
        "label": "自研 302 / CAS 引擎",
        "ok": dl_ok,
        "latency_ms": int((time.monotonic() - t_dl) * 1000),
        "message": dl_msg,
        "fix_route": None if dl_ok else "/settings?section=dl302",
        "fix_label": None if dl_ok else "检查 302 引擎",
    }


def collect_health_probes_db_snapshot(db: Session) -> dict[str, Any]:
    """一次性读取全部健康探针所需的数据库配置与计数，便于调用方尽快归还 DB 连接。"""
    db_ok, db_ms, db_msg = ping_database(db)
    accounts = list(db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True))).all())
    active_cnt = sum(1 for a in accounts if str(a.runtime_status or "").lower() == "active")

    tmdb_row = db.scalars(select(TMDBSetting).order_by(TMDBSetting.id.asc())).first()
    tmdb_runtime = tmdb_settings_service.get_tmdb_runtime_config(tmdb_row) if tmdb_row is not None else {}
    tmdb_api_key = str(tmdb_runtime.get("api_key") or "").strip()
    raw_tmdb_cfg = None
    if not tmdb_api_key and tmdb_row is not None:
        try:
            raw_tmdb_cfg = db.execute(
                text("SELECT config_json FROM tmdb_settings WHERE id = :id"),
                {"id": int(tmdb_row.id)},
            ).scalar_one_or_none()
        except Exception as exc:
            logger.debug("inspect raw tmdb config_json failed: %s", exc)

    ai_cfg = ai_provider.load_ai_config(db)
    targets = list(db.scalars(select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))).all())
    ok_targets = sum(1 for t in targets if t.last_test_ok is True)
    total_targets = len(targets)

    if tmdb_api_key:
        try:
            load_outbound_proxy_config(db)
        except Exception as exc:
            logger.debug("reload outbound proxy config before tmdb probe skipped: %s", exc)

    return {
        "db_ok": db_ok,
        "db_ms": db_ms,
        "db_msg": db_msg,
        "accounts_total": len(accounts),
        "accounts_active": active_cnt,
        "tmdb_api_key": tmdb_api_key,
        "raw_tmdb_cfg": raw_tmdb_cfg,
        "ai_cfg": ai_cfg,
        "ok_targets": ok_targets,
        "total_targets": total_targets,
    }


def _evaluate_tmdb_probe(
    *,
    tmdb_api_key: str,
    raw_tmdb_cfg: Any,
    refresh: bool,
    probe_cache: dict[str, tuple[float, bool, int, str]],
    probe_cache_lock: Any,
    probe_ttl_seconds: float,
    probe_fn: Callable[[str], tuple[bool, int, str]],
) -> dict[str, Any]:
    if not tmdb_api_key:
        tmdb_ok = False
        tmdb_latency_ms = 0
        if verify_encrypted_secret(raw_tmdb_cfg) == "corrupted":
            tmdb_message = "TMDB 密文与当前主密钥不匹配，请在设置页重新保存 API Key"
        else:
            tmdb_message = "未配置 TMDB API Key"
    else:
        key_fp = hashlib.sha256(tmdb_api_key.encode("utf-8")).hexdigest()[:16]
        now_mono = time.monotonic()
        cached_probe: tuple[float, bool, int, str] | None = None
        if not refresh:
            with probe_cache_lock:
                hit = probe_cache.get(key_fp)
                if hit is not None and (now_mono - hit[0]) < probe_ttl_seconds:
                    cached_probe = hit
        if cached_probe is not None:
            _, tmdb_ok, tmdb_latency_ms, tmdb_message = cached_probe
        else:
            probe_ok, probe_ms, probe_detail = probe_fn(tmdb_api_key)
            tmdb_ok = bool(probe_ok)
            tmdb_latency_ms = int(probe_ms)
            if tmdb_ok:
                tmdb_message = "连接正常（API Key 已验证）"
            else:
                safe_err = mask_secrets(probe_detail)[:100]
                tmdb_message = f"API Key 已配置但连接失败（{safe_err}）" if safe_err else "API Key 已配置但连接失败"
            with probe_cache_lock:
                probe_cache.clear()
                probe_cache[key_fp] = (now_mono, tmdb_ok, tmdb_latency_ms, tmdb_message)
    return {
        "key": "tmdb",
        "label": "TMDB 刮削/识别",
        "ok": tmdb_ok,
        "latency_ms": tmdb_latency_ms,
        "message": tmdb_message,
        "fix_route": None if tmdb_ok else "/settings?section=engines&sub=tmdb",
        "fix_label": None if tmdb_ok else "配置 TMDB Key",
    }


def run_health_probes(
    db: Session,
    *,
    refresh: bool,
    probe_cache: dict[str, tuple[float, bool, int, str]],
    probe_cache_lock: Any,
    probe_ttl_seconds: float,
    probe_fn: Callable[[str], tuple[bool, int, str]],
) -> dict[str, Any]:
    snap = collect_health_probes_db_snapshot(db)
    # 释放数据库连接，严禁持 DB 连接跨越外部网络 HTTP 探活
    db.close()

    accounts_total = int(snap["accounts_total"])
    active_cnt = int(snap["accounts_active"])
    drives_ok = (active_cnt == accounts_total) if accounts_total else True

    ai_cfg = snap["ai_cfg"]
    ai_ok = bool(ai_cfg.available) if ai_cfg.enabled else True
    ai_message = (
        f"已启用（{ai_cfg.model}）"
        if ai_cfg.available
        else ("已启用但配置不完整" if ai_cfg.enabled else "未启用（按需开启）")
    )
    ai_fix_label: str | None = None if ai_ok else "补全 AI 配置"
    if ai_cfg.enabled and ai_cfg.available:
        ai_open, ai_rem_s, ai_reason = outbound_probe_coordinator.is_open("ai_provider")
        if ai_open:
            ai_ok = False
            ai_rem_int = max(1, int(math.ceil(ai_rem_s)))
            ai_message = f"AI 接口熔断冷却中（剩余约 {ai_rem_int} 秒：{ai_reason or '上游连续失败'}）"
            ai_fix_label = "检查 AI 配置"
    ok_targets = int(snap["ok_targets"])
    total_targets = int(snap["total_targets"])
    targets_ok = (ok_targets == total_targets) if total_targets else True

    probes: list[dict[str, Any]] = [
        {
            "key": "database",
            "label": "数据库",
            "ok": bool(snap["db_ok"]),
            "latency_ms": int(snap["db_ms"]),
            "message": str(snap["db_msg"]),
        },
        _probe_dl302_engine(),
        {
            "key": "drive_accounts",
            "label": "网盘账号",
            "ok": drives_ok,
            "latency_ms": 0,
            "message": f"在线 {active_cnt} / 启用 {accounts_total}" if accounts_total else "尚未添加启用账号",
            "fix_route": "/drives" if (not accounts_total or not drives_ok) else None,
            "fix_label": ("添加网盘账号" if not accounts_total else "修复网盘登录") if (not accounts_total or not drives_ok) else None,
        },
        _evaluate_tmdb_probe(
            tmdb_api_key=str(snap["tmdb_api_key"]),
            raw_tmdb_cfg=snap["raw_tmdb_cfg"],
            refresh=refresh,
            probe_cache=probe_cache,
            probe_cache_lock=probe_cache_lock,
            probe_ttl_seconds=probe_ttl_seconds,
            probe_fn=probe_fn,
        ),
        {
            "key": "ai_provider",
            "label": "AI 兜底识别",
            "ok": ai_ok,
            "latency_ms": 0,
            "message": ai_message,
            "fix_route": None if ai_ok else "/settings?section=engines&sub=ai",
            "fix_label": ai_fix_label,
        },
        {
            "key": "media_targets",
            "label": "外部媒体库目标",
            "ok": targets_ok,
            "latency_ms": 0,
            "message": f"最近测试通过 {ok_targets}/{total_targets}" if total_targets else "未配置外部媒体库",
            "fix_route": None if targets_ok else "/settings?section=media_library&sub=targets",
            "fix_label": None if targets_ok else "检查媒体库连接",
        },
    ]

    failed_count = sum(1 for p in probes if not bool(p.get("ok")))
    overall_ok = failed_count == 0
    return {
        "status": "ok" if overall_ok else "degraded",
        "ok": overall_ok,
        "failed_count": failed_count,
        "ok_count": len(probes) - failed_count,
        "version": APP_VERSION,
        "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "probes": probes,
    }
