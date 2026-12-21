from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import re
import threading
import time
from typing import Any
from urllib.parse import unquote
import xml.etree.ElementTree as ET

from fastapi import APIRouter, Depends, Query, Response
import requests
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import mask_secrets
from app.core.outbound import build_proxies
from app.core.permissions import TASK_READ
from app.core.version import (
    APP_BRAND,
    APP_VERSION,
    get_github_repo,
    get_github_url,
    get_telegram_group_handle,
    get_telegram_group_url,
)
from app.db.session import get_db
from app.services import health_probes as health_probes_service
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
    db_connected, _, _ = health_probes_service.ping_database(db)

    build_sha = (os.getenv("BUILD_SHA") or "").strip() or None
    env_tag = (os.getenv("BUILD_TAG") or "").strip()
    build_tag = env_tag if env_tag and env_tag.lower() not in ("latest", "dev") else APP_VERSION

    return {
        "status": "ok" if db_connected else "degraded",
        "db_connected": db_connected,
        **health_probes_service.dataplane_readiness(db, db_connected=db_connected),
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


@router.get("/health/ready")
def readiness(response: Response, db: Session = Depends(get_db)):
    state = health(db)
    ready = state["db_connected"] and state["dataplane_ready"] is not False
    if not ready:
        response.status_code = 503
        state["status"] = "unavailable"
    return {**state, "ready": ready}


@router.get("/health/probes", dependencies=[Depends(require_permissions(TASK_READ))])
def health_probes(
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-047 / v2.34.0: 依赖连通性探针汇总（数据库 / 自研 302 与 CAS / 网盘账号 / TMDB / AI / 媒体库目标），只读不泄露密钥。"""
    _ = current
    return health_probes_service.run_health_probes(
        db,
        refresh=bool(refresh),
        probe_cache=_TMDB_PROBE_CACHE,
        probe_cache_lock=_TMDB_PROBE_CACHE_LOCK,
        probe_ttl_seconds=_TMDB_PROBE_TTL_SECONDS,
        probe_fn=_probe_tmdb_connectivity,
    )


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
