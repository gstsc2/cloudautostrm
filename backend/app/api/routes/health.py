from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import os
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.crypto import verify_encrypted_secret
from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import mask_secrets
from app.core.outbound import load_outbound_proxy_config
from app.core.permissions import TASK_READ
from app.core.version import APP_BRAND, APP_VERSION
from app.db.session import get_db, healthcheck_sql
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.tmdb_setting import TMDBSetting
from app.services import dl2_redirect, dl2_reverse_proxy, native_cas, tmdb_settings as tmdb_settings_service
from app.services.monitor_organize import ai_provider
from app.thirdparty.tmdb_client import TMDBClient


router = APIRouter()
logger = logging.getLogger(__name__)

# R2-77: TMDB 连通性真实探活缓存（5 分钟 TTL，按 API Key 摘要隔离；改 Key 后立即失效）
_TMDB_PROBE_CACHE_LOCK = threading.Lock()
_TMDB_PROBE_CACHE: dict[str, tuple[float, bool, int, str]] = {}
_TMDB_PROBE_TTL_SECONDS = 300.0


def clear_tmdb_probe_cache() -> None:
    with _TMDB_PROBE_CACHE_LOCK:
        _TMDB_PROBE_CACHE.clear()


def _probe_tmdb_connectivity(api_key: str, *, timeout: float | None = None) -> tuple[bool, int, str]:
    client = TMDBClient(api_key=api_key)
    return client.probe_connectivity(timeout=timeout)


@router.get("/health")
def health(db: Session = Depends(get_db)):
    db_connected = False
    try:
        db.execute(text(healthcheck_sql()))
        db_connected = True
    except Exception:
        db_connected = False

    build_sha = (os.getenv("BUILD_SHA") or "").strip() or None
    env_tag = (os.getenv("BUILD_TAG") or "").strip()
    build_tag = env_tag if env_tag and env_tag.lower() not in ("latest", "dev") else APP_VERSION

    return {
        "status": "ok" if db_connected else "degraded",
        "db_connected": db_connected,
        "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "app": APP_BRAND,
        "version": APP_VERSION,
        "build_sha": build_sha,
        "build_tag": build_tag,
    }


@router.get("/health/probes", dependencies=[Depends(require_permissions(TASK_READ))])
def health_probes(
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-047 / v2.34.0: 依赖连通性探针汇总（数据库 / 自研 302 与 CAS / 网盘账号 / TMDB / AI / 媒体库目标），只读不泄露密钥。"""
    probes: list[dict[str, Any]] = []

    # 1. 数据库
    t0 = time.monotonic()
    try:
        db.execute(text(healthcheck_sql()))
        probes.append({"key": "database", "label": "数据库", "ok": True, "latency_ms": int((time.monotonic() - t0) * 1000), "message": "连接正常"})
    except Exception as exc:
        probes.append({"key": "database", "label": "数据库", "ok": False, "latency_ms": int((time.monotonic() - t0) * 1000), "message": str(exc)[:120]})

    # 2. v2.34.0: 自研纯 Python 302 / CAS 引擎（已彻底替代已移除的 Go dl302 :9000/:9001）
    t_dl = time.monotonic()
    try:
        dl2_on = dl2_redirect.is_dl2_enabled()
        drive_cnt = len(dl2_redirect.DL2_DRIVE_SPECS)
        cas_stats = native_cas.get_native_cas_engine_stats()
        rp_status = dl2_reverse_proxy.get_reverse_proxy_status()
        cas_ok = bool(cas_stats.get("native_enabled"))
        rp_note = (
            f"可选反代监听 {len(rp_status.get('listeners') or [])} 端口"
            if rp_status.get("enabled")
            else "可选反代关闭"
        )
        dl_ok = bool(dl2_on and cas_ok)
        dl_msg = (
            f"纯 Python /dl2/ 已就绪（{drive_cnt} 盘）· 自研 CAS 正常 · {rp_note}"
            if dl_ok
            else f"/dl2/={'开启' if dl2_on else '已关闭(DL2_ENABLED=0)'} · 自研 CAS={'开启' if cas_ok else '关闭'}"
        )
    except Exception as exc:
        dl_ok = False
        dl_msg = f"自研 302/CAS 探针异常：{str(exc)[:100]}"
    probes.append(
        {
            "key": "dl302",
            "label": "自研 302 / CAS 引擎",
            "ok": dl_ok,
            "latency_ms": int((time.monotonic() - t_dl) * 1000),
            "message": dl_msg,
        }
    )

    # 3. 网盘账号健康度
    accounts = list(db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True))).all())
    active_cnt = sum(1 for a in accounts if str(a.runtime_status or "").lower() == "active")
    probes.append(
        {
            "key": "drive_accounts",
            "label": "网盘账号",
            "ok": active_cnt > 0 if accounts else True,
            "latency_ms": 0,
            "message": f"在线 {active_cnt} / 启用 {len(accounts)}" if accounts else "尚未添加启用账号",
        }
    )

    # 4. TMDB 配置与真实连通性探活（R2-68 + R2-77: 解密 api_key + 3s 真实探活 + 5 分钟缓存）
    tmdb_row = db.scalars(select(TMDBSetting).order_by(TMDBSetting.id.asc())).first()
    tmdb_runtime = tmdb_settings_service.get_tmdb_runtime_config(tmdb_row) if tmdb_row is not None else {}
    tmdb_api_key = str(tmdb_runtime.get("api_key") or "").strip()
    if not tmdb_api_key:
        tmdb_ok = False
        tmdb_latency_ms = 0
        raw_tmdb_cfg = None
        if tmdb_row is not None:
            try:
                raw_tmdb_cfg = db.execute(
                    text("SELECT config_json FROM tmdb_settings WHERE id = :id"),
                    {"id": int(tmdb_row.id)},
                ).scalar_one_or_none()
            except Exception as exc:
                logger.debug("inspect raw tmdb config_json failed: %s", exc)
        if verify_encrypted_secret(raw_tmdb_cfg) == "corrupted":
            tmdb_message = "TMDB 密文与当前主密钥不匹配，请在设置页重新保存 API Key"
        else:
            tmdb_message = "未配置 TMDB API Key"
    else:
        # 刷新进程内出站代理缓存，确保探活复用最新 tmdb 出站代理配置
        try:
            load_outbound_proxy_config(db)
        except Exception as exc:
            logger.debug("reload outbound proxy config before tmdb probe skipped: %s", exc)
        key_fp = hashlib.sha256(tmdb_api_key.encode("utf-8")).hexdigest()[:16]
        now_mono = time.monotonic()
        cached_probe: tuple[float, bool, int, str] | None = None
        if not refresh:
            with _TMDB_PROBE_CACHE_LOCK:
                hit = _TMDB_PROBE_CACHE.get(key_fp)
                if hit is not None and (now_mono - hit[0]) < _TMDB_PROBE_TTL_SECONDS:
                    cached_probe = hit
        if cached_probe is not None:
            _, tmdb_ok, tmdb_latency_ms, tmdb_message = cached_probe
        else:
            probe_ok, probe_ms, probe_detail = _probe_tmdb_connectivity(tmdb_api_key)
            tmdb_ok = bool(probe_ok)
            tmdb_latency_ms = int(probe_ms)
            if tmdb_ok:
                tmdb_message = "连接正常（API Key 已验证）"
            else:
                safe_err = mask_secrets(probe_detail)[:100]
                tmdb_message = f"API Key 已配置但连接失败（{safe_err}）" if safe_err else "API Key 已配置但连接失败"
            with _TMDB_PROBE_CACHE_LOCK:
                _TMDB_PROBE_CACHE.clear()
                _TMDB_PROBE_CACHE[key_fp] = (now_mono, tmdb_ok, tmdb_latency_ms, tmdb_message)
    probes.append(
        {
            "key": "tmdb",
            "label": "TMDB 刮削/识别",
            "ok": tmdb_ok,
            "latency_ms": tmdb_latency_ms,
            "message": tmdb_message,
        }
    )

    # 5. AI 兜底识别配置
    ai_cfg = ai_provider.load_ai_config(db)
    probes.append(
        {
            "key": "ai_provider",
            "label": "AI 兜底识别",
            "ok": bool(ai_cfg.available) if ai_cfg.enabled else True,
            "latency_ms": 0,
            "message": f"已启用（{ai_cfg.model}）" if ai_cfg.available else ("已启用但配置不完整" if ai_cfg.enabled else "未启用（按需开启）"),
        }
    )

    # 6. 外部媒体库目标（Emby / Plex / 飞牛）
    targets = list(db.scalars(select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))).all())
    ok_targets = sum(1 for t in targets if t.last_test_ok is True)
    probes.append(
        {
            "key": "media_targets",
            "label": "外部媒体库目标",
            "ok": (ok_targets == len(targets)) if targets else True,
            "latency_ms": 0,
            "message": f"最近测试通过 {ok_targets}/{len(targets)}" if targets else "未配置外部媒体库",
        }
    )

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
