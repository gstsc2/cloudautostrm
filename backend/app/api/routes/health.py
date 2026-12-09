from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import os
import re
import threading
import time
from typing import Any
from urllib.parse import unquote
import xml.etree.ElementTree as ET

from fastapi import APIRouter, Depends, Query
import requests
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.crypto import verify_encrypted_secret
from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import mask_secrets
from app.core.outbound import build_proxies, load_outbound_proxy_config
from app.core.permissions import TASK_READ
from app.core.playback_contract import DL2_DRIVE_SPECS
from app.core.version import (
    APP_BRAND,
    APP_VERSION,
    get_github_repo,
    get_github_url,
    get_telegram_group_handle,
    get_telegram_group_url,
)
from app.db.session import get_db, healthcheck_sql
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.tmdb_setting import TMDBSetting
from app.services import core_client, tmdb_settings as tmdb_settings_service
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
    except Exception as exc:
        logger.debug("health db ping failed: %s", exc)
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
        "github_repo": get_github_repo(),
        "github_url": get_github_url(),
        "telegram_group_url": get_telegram_group_url(),
        "telegram_group_handle": get_telegram_group_handle(),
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

    # 2. v2.34.0 / v2.46.1 / v2.61.0: 自研纯 Python 302 / CAS 引擎（经 core_client / playback_sync 探测，absent 态明确标识边车缺失）
    t_dl = time.monotonic()
    try:
        from app.services.playback_sync import is_control_with_split_playback, probe_playback_process

        core_mode = core_client.get_core_mode()
        if core_mode == "absent":
            dl_ok = False
            dl_msg = "核心边车未安装/未启用（CORE_ENGINE_UNAVAILABLE）：请挂载 cloudautostrm-core 或配置 CORE_BASE_URL"
        else:
            dl2_on = core_client.is_dl2_enabled_runtime()
            drive_cnt = len(DL2_DRIVE_SPECS)
            cas_stats = core_client.get_cas_engine_stats()
            cas_ok = bool(cas_stats.get("native_enabled"))
            if is_control_with_split_playback():
                pb_probe = probe_playback_process(timeout=2.0)
                pb_ok = bool(pb_probe.get("ok"))
                pb_reachable = bool(pb_probe.get("reachable", pb_ok or isinstance(pb_probe.get("data"), dict)))
                pb_data = pb_probe.get("data") if isinstance(pb_probe.get("data"), dict) else {}
                rp_status = pb_data.get("reverse_proxy") if isinstance(pb_data.get("reverse_proxy"), dict) else {}
                mode_tag = f"双进程隔离 :8001 ({pb_probe.get('latency_ms', 0)}ms)"
            elif core_mode == "external":
                pb_probe = core_client.probe_core_health(timeout=2.0)
                pb_ok = bool(pb_probe.get("ok"))
                pb_reachable = bool(pb_probe.get("reachable", pb_ok or isinstance(pb_probe.get("data"), dict)))
                pb_data = pb_probe.get("data") if isinstance(pb_probe.get("data"), dict) else {}
                rp_status = pb_data.get("reverse_proxy") if isinstance(pb_data.get("reverse_proxy"), dict) else {}
                mode_tag = f"外部核心边车 ({pb_probe.get('latency_ms', 0)}ms)"
            else:
                pb_ok = True
                pb_reachable = True
                pb_probe = {}
                rp_status = core_client.get_reverse_proxy_status()
                mode_tag = "单进程模式"
            rp_enabled = bool(rp_status.get("enabled"))
            rp_listeners = rp_status.get("listeners") or []
            rp_listening_cnt = sum(1 for item in rp_listeners if bool(item.get("listening")))
            rp_err = str(rp_status.get("last_error") or "").strip()
            rp_ok = (not rp_enabled) or (
                (not rp_err)
                and (len(rp_listeners) == 0 or rp_listening_cnt == len(rp_listeners))
            )
            if rp_enabled:
                rp_note = (
                    f"可选反代异常（监听 {rp_listening_cnt}/{len(rp_listeners)} 端口：{rp_err[:80]}）"
                    if rp_err
                    else f"可选反代监听 {rp_listening_cnt}/{len(rp_listeners)} 端口"
                )
            else:
                rp_note = "可选反代关闭"
            dl_ok = bool(dl2_on and cas_ok and rp_ok and pb_ok)
            if not pb_reachable:
                dl_msg = f"独立播放进程 :8001 不可达（{pb_probe.get('error') or 'unreachable'}）· 自研 CAS={'开启' if cas_ok else '关闭'}"
            elif not pb_ok:
                dl_msg = f"独立播放进程 :8001 异常（{rp_note if not rp_ok else (pb_probe.get('error') or 'unhealthy')}）· 自研 CAS={'开启' if cas_ok else '关闭'}"
            else:
                dl_msg = (
                    f"纯 Python /dl2/ 已就绪（{drive_cnt} 盘 · {mode_tag}）· 自研 CAS 正常 · {rp_note}"
                    if dl_ok
                    else f"/dl2/={'开启' if dl2_on else '已关闭(DL2_ENABLED=0)'} · 自研 CAS={'开启' if cas_ok else '关闭'} · {rp_note}"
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
            "fix_route": None if dl_ok else "/settings?section=dl302",
            "fix_label": None if dl_ok else "检查 302 引擎",
        }
    )

    # 3. 网盘账号健康度
    accounts = list(db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True))).all())
    active_cnt = sum(1 for a in accounts if str(a.runtime_status or "").lower() == "active")
    drives_ok = (active_cnt == len(accounts)) if accounts else True
    probes.append(
        {
            "key": "drive_accounts",
            "label": "网盘账号",
            "ok": drives_ok,
            "latency_ms": 0,
            "message": f"在线 {active_cnt} / 启用 {len(accounts)}" if accounts else "尚未添加启用账号",
            "fix_route": "/drives" if (not accounts or not drives_ok) else None,
            "fix_label": ("添加网盘账号" if not accounts else "修复网盘登录") if (not accounts or not drives_ok) else None,
        }
    )

    # 4. TMDB 配置与真实连通性探活（R2-68 + R2-77: 解密 api_key + 3s 真实探活 + 5 分钟缓存）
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
    # 5. 先一次性读完所有数据库配置（AI / 外部媒体库目标 / TMDB / 出站代理）后立即归还连接池，再发起外网 TMDB 探活（P1-3 M-16）
    ai_cfg = ai_provider.load_ai_config(db)
    targets = list(db.scalars(select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))).all())
    ok_targets = sum(1 for t in targets if t.last_test_ok is True)
    total_targets = len(targets)

    if tmdb_api_key:
        try:
            load_outbound_proxy_config(db)
        except Exception as exc:
            logger.debug("reload outbound proxy config before tmdb probe skipped: %s", exc)

    # 释放数据库连接，严禁持 DB 连接跨越外部网络 HTTP 探活
    db.close()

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
            "fix_route": None if tmdb_ok else "/settings?section=engines&sub=tmdb",
            "fix_label": None if tmdb_ok else "配置 TMDB Key",
        }
    )

    ai_ok = bool(ai_cfg.available) if ai_cfg.enabled else True
    probes.append(
        {
            "key": "ai_provider",
            "label": "AI 兜底识别",
            "ok": ai_ok,
            "latency_ms": 0,
            "message": f"已启用（{ai_cfg.model}）" if ai_cfg.available else ("已启用但配置不完整" if ai_cfg.enabled else "未启用（按需开启）"),
            "fix_route": None if ai_ok else "/settings?section=engines&sub=ai",
            "fix_label": None if ai_ok else "补全 AI 配置",
        }
    )

    targets_ok = (ok_targets == total_targets) if total_targets else True
    probes.append(
        {
            "key": "media_targets",
            "label": "外部媒体库目标",
            "ok": targets_ok,
            "latency_ms": 0,
            "message": f"最近测试通过 {ok_targets}/{total_targets}" if total_targets else "未配置外部媒体库",
            "fix_route": None if targets_ok else "/settings?section=media_library",
            "fix_label": None if targets_ok else "检查媒体库连接",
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


_VERSION_CHECK_CACHE_LOCK = threading.Lock()
_VERSION_CHECK_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_VERSION_CHECK_TTL_SECONDS = 600.0
_SEMVER_RE = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_RELEASE_TAG_LOC_RE = re.compile(r"/releases/tag/([^/?#]+)")


def clear_version_check_cache() -> None:
    with _VERSION_CHECK_CACHE_LOCK:
        _VERSION_CHECK_CACHE.clear()


def _parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.search(str(raw or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def _pick_latest_tag_from_names(tag_entries: list[tuple[str, str | None]]) -> tuple[str | None, str | None]:
    parsed: list[tuple[tuple[int, int, int], str, str | None]] = []
    for name, pub in tag_entries:
        tname = str(name or "").strip()
        if not tname:
            continue
        sv = _parse_semver(tname)
        if sv is not None:
            parsed.append((sv, tname, pub))
    if parsed:
        parsed.sort(key=lambda x: x[0], reverse=True)
        return parsed[0][1], parsed[0][2]
    for name, pub in tag_entries:
        tname = str(name or "").strip()
        if tname:
            return tname, pub
    return None, None


def _fetch_github_latest_via_web(
    repo: str,
    github_url: str,
    proxies: dict[str, str] | None,
) -> tuple[str | None, str, str | None, str | None, str | None]:
    """v2.37.12: 零 API 配额限制回退通道（github.com/releases/latest 302 重定向 + tags.atom），避免共享代理 IP 触发 api.github.com 403 限流。"""
    web_headers = {
        "User-Agent": f"{APP_BRAND}/{APP_VERSION}",
        "Accept": "text/html,application/xhtml+xml,application/atom+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    latest_web_url = f"https://github.com/{repo}/releases/latest"
    r_web = requests.get(
        latest_web_url,
        headers=web_headers,
        proxies=proxies,
        allow_redirects=False,
        timeout=(5, 8),
    )
    if r_web.status_code == 404:
        raise RuntimeError("GitHub 仓库不存在或为私有仓库（HTTP 404）")
    if r_web.status_code in (301, 302, 303, 307, 308):
        loc = str(r_web.headers.get("Location") or r_web.headers.get("location") or "").strip()
        m = _RELEASE_TAG_LOC_RE.search(loc)
        if m:
            tag = unquote(m.group(1)).strip()
            if tag:
                return tag, f"{github_url}/releases/tag/{tag}", tag, None, None
    elif r_web.status_code != 200:
        raise RuntimeError(f"GitHub 网页重定向返回 HTTP {r_web.status_code}")

    # 尚无正式 Release（例如重定向到了 /releases）时，读取零限额的 tags.atom
    tags_atom_url = f"https://github.com/{repo}/tags.atom"
    r_atom = requests.get(
        tags_atom_url,
        headers=web_headers,
        proxies=proxies,
        timeout=(5, 8),
    )
    if r_atom.status_code == 404:
        raise RuntimeError("GitHub 仓库不存在或为私有仓库（HTTP 404）")
    if r_atom.status_code != 200:
        raise RuntimeError(f"GitHub tags.atom 返回 HTTP {r_atom.status_code}")

    root = ET.fromstring(r_atom.text or "")
    entries: list[tuple[str, str | None]] = []
    for elem in root.iter():
        if not elem.tag.endswith("entry"):
            continue
        title_txt = ""
        updated_txt: str | None = None
        for child in elem:
            if child.tag.endswith("title") and child.text:
                title_txt = child.text.strip()
            elif child.tag.endswith("updated") and child.text:
                updated_txt = child.text.strip()
        if title_txt:
            entries.append((title_txt, updated_txt))

    latest_tag, pub_at = _pick_latest_tag_from_names(entries)
    if latest_tag:
        return latest_tag, f"{github_url}/releases/tag/{latest_tag}", latest_tag, None, pub_at
    return None, f"{github_url}/releases", None, None, None


@router.get("/health/version-check")
def check_github_version(
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """v2.37.11 / v2.37.12: 检查 GitHub 最新 Release / Tag 并与当前版本比对（10 分钟缓存，支持出站代理、可选 GITHUB_TOKEN 与零限额 Web/Atom 回退）。"""
    del current
    repo = get_github_repo()
    github_url = get_github_url()
    env_tag = (os.getenv("BUILD_TAG") or "").strip()
    current_version = env_tag if env_tag and env_tag.lower() not in ("latest", "dev") else APP_VERSION

    now_mono = time.monotonic()
    if not refresh:
        with _VERSION_CHECK_CACHE_LOCK:
            hit = _VERSION_CHECK_CACHE.get(repo)
            if hit is not None and (now_mono - hit[0]) < _VERSION_CHECK_TTL_SECONDS:
                cached_payload = dict(hit[1])
                cached_payload["current_version"] = current_version
                cached_payload["cached"] = True
                return cached_payload

    checked_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{APP_BRAND}/{APP_VERSION}",
    }
    gh_token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    release_api = f"https://api.github.com/repos/{repo}/releases/latest"
    tags_api = f"https://api.github.com/repos/{repo}/tags"
    proxies = build_proxies("", target_url=release_api, db=db)
    # P1-3 (M-16): 读取代理配置后立即归还连接池，禁止持 DB 连接跨 GitHub 外网 HTTP 请求
    db.close()

    latest_version: str | None = None
    release_url: str = f"{github_url}/releases"
    release_name: str | None = None
    release_notes: str | None = None
    published_at: str | None = None
    api_err: Exception | None = None
    need_web_fallback = False

    try:
        resp = requests.get(release_api, headers=headers, proxies=proxies, timeout=(5, 8))
        if resp.status_code == 200:
            data = resp.json() if resp.text else {}
            if isinstance(data, dict):
                latest_version = str(data.get("tag_name") or data.get("name") or "").strip() or None
                release_url = str(data.get("html_url") or release_url).strip() or release_url
                release_name = str(data.get("name") or "").strip() or latest_version
                body_txt = str(data.get("body") or "").strip()
                release_notes = body_txt[:600] if body_txt else None
                published_at = str(data.get("published_at") or "").strip() or None
        elif resp.status_code == 404:
            # 仓库尚未创建正式 Release 时自动回退读取 Git Tags
            r_tags = requests.get(tags_api, params={"per_page": 10}, headers=headers, proxies=proxies, timeout=(5, 8))
            if r_tags.status_code == 200:
                tags = r_tags.json() if r_tags.text else []
                if isinstance(tags, list) and tags:
                    tag_pairs = [(str(t.get("name") or "").strip(), None) for t in tags if isinstance(t, dict)]
                    latest_version, _ = _pick_latest_tag_from_names(tag_pairs)
                    if latest_version:
                        release_url = f"{github_url}/releases/tag/{latest_version}"
                        release_name = latest_version
            elif r_tags.status_code in (403, 429):
                need_web_fallback = True
                api_err = RuntimeError(f"GitHub Tags 接口返回 HTTP {r_tags.status_code}")
            elif r_tags.status_code != 404:
                need_web_fallback = True
                api_err = RuntimeError(f"GitHub Tags 接口返回 HTTP {r_tags.status_code}")
        elif resp.status_code in (403, 429):
            need_web_fallback = True
            err_msg = ""
            try:
                err_msg = str((resp.json() or {}).get("message") or "").strip()
            except Exception as exc:
                logger.debug("parse github error body failed: %s", exc)
            api_err = RuntimeError(f"GitHub API 返回 HTTP {resp.status_code}{f'（{err_msg[:80]}）' if err_msg else ''}")
        else:
            need_web_fallback = True
            err_msg = ""
            try:
                err_msg = str((resp.json() or {}).get("message") or "").strip()
            except Exception as exc:
                logger.debug("parse github error body failed: %s", exc)
            api_err = RuntimeError(f"GitHub API 返回 HTTP {resp.status_code}{f'（{err_msg[:80]}）' if err_msg else ''}")
    except Exception as exc:
        need_web_fallback = True
        api_err = exc

    if need_web_fallback:
        logger.debug("github api version-check fallback to web/atom for %s: %s", repo, api_err)
        try:
            latest_version, release_url, release_name, release_notes, published_at = _fetch_github_latest_via_web(
                repo, github_url, proxies
            )
            api_err = None
        except Exception as web_exc:
            logger.debug("github web/atom fallback failed for %s: %s", repo, web_exc)
            api_err = web_exc

    if api_err is not None:
        safe_err = mask_secrets(str(api_err))[:160]
        return {
            "ok": False,
            "status": "error",
            "current_version": current_version,
            "latest_version": None,
            "has_update": False,
            "github_repo": repo,
            "github_url": github_url,
            "release_url": release_url,
            "release_name": None,
            "release_notes": None,
            "published_at": None,
            "checked_at": checked_at,
            "cached": False,
            "error": safe_err,
            "message": f"检查 GitHub 更新失败：{safe_err}",
        }

    if not latest_version:
        result = {
            "ok": True,
            "status": "no_release",
            "current_version": current_version,
            "latest_version": None,
            "has_update": False,
            "github_repo": repo,
            "github_url": github_url,
            "release_url": f"{github_url}/releases",
            "release_name": None,
            "release_notes": None,
            "published_at": None,
            "checked_at": checked_at,
            "cached": False,
            "error": None,
            "message": f"GitHub 仓库暂未发布 Release/Tag（当前版本 {current_version}）",
        }
    else:
        cur_sv = _parse_semver(current_version)
        lat_sv = _parse_semver(latest_version)
        if cur_sv is not None and lat_sv is not None:
            has_update = lat_sv > cur_sv
        else:
            has_update = latest_version.lstrip("vV") != current_version.lstrip("vV")
        result = {
            "ok": True,
            "status": "update_available" if has_update else "up_to_date",
            "current_version": current_version,
            "latest_version": latest_version,
            "has_update": has_update,
            "github_repo": repo,
            "github_url": github_url,
            "release_url": release_url,
            "release_name": release_name,
            "release_notes": release_notes,
            "published_at": published_at,
            "checked_at": checked_at,
            "cached": False,
            "error": None,
            "message": (
                f"发现新版本 {latest_version}（当前 {current_version}）"
                if has_update
                else f"当前已是最新版本 {current_version}"
            ),
        }

    with _VERSION_CHECK_CACHE_LOCK:
        _VERSION_CHECK_CACHE[repo] = (now_mono, dict(result))
    return result
