from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid

from urllib.parse import urljoin, urlparse, urlunparse

from fastapi import Response
from fastapi.responses import FileResponse, StreamingResponse
import requests
from starlette.background import BackgroundTask

from app.core.net_safety import validate_outbound_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProxyImageCacheConfig:
    enabled: bool
    cache_dir: str
    ttl_seconds: int
    max_file_bytes: int
    max_total_bytes: int


_SHARD_LOCK_COUNT = 128
_SHARD_LOCKS: tuple[threading.Lock, ...] = tuple(threading.Lock() for _ in range(_SHARD_LOCK_COUNT))
_DEFAULT_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_REDIRECT_HOPS = 5


def _is_allowed_douban_url(raw_url: str) -> bool:
    try:
        parsed = urlparse(raw_url)
    except Exception as exc:
        logger.debug("proxy_image parse url failed: %s", exc)
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not (host in ("doubanio.com", "douban.com") or host.endswith(".doubanio.com") or host.endswith(".douban.com")):
        return False
    try:
        validate_outbound_url(raw_url, allow_private_networks=False, allow_loopback=False, resolve_dns=True)
    except ValueError as exc:
        logger.debug("proxy_image outbound validation rejected url: %s", exc)
        return False
    return True


_DOUBAN_IMG_HOST_RE = re.compile(r"^img\d+\.doubanio\.com$", re.IGNORECASE)
_DOUBAN_IMG_MIRROR_HOSTS: tuple[str, ...] = ("img1.doubanio.com", "img2.doubanio.com", "img3.doubanio.com")


def _douban_mirror_candidate_urls(raw_url: str) -> list[str]:
    """当豆瓣 img9 等边缘节点触发 TencentEdgeOne HTML 挑战页时，构造同路径镜像域兜底候选。"""
    candidates = [raw_url]
    try:
        parsed = urlparse(raw_url)
    except Exception as exc:
        logger.debug("proxy_image mirror parse skipped: %s", exc)
        return candidates
    host = (parsed.hostname or "").lower()
    if not _DOUBAN_IMG_HOST_RE.match(host):
        return candidates
    port_suffix = f":{parsed.port}" if parsed.port else ""
    for mirror in _DOUBAN_IMG_MIRROR_HOSTS:
        if mirror == host:
            continue
        candidates.append(urlunparse(parsed._replace(netloc=f"{mirror}{port_suffix}")))
    return candidates


def _safe_fetch_image_single(
    session: requests.Session,
    url: str,
    headers: dict[str, str] | None = None,
) -> requests.Response | None:
    """安全拉取单条豆瓣图片 URL：禁用自动跳转，逐跳校验豆瓣域名与出站安全边界，防开放重定向 SSRF。"""
    cur_url = url
    for _ in range(_MAX_REDIRECT_HOPS + 1):
        if not _is_allowed_douban_url(cur_url):
            return None
        res = session.get(cur_url, stream=True, timeout=15, headers=headers, allow_redirects=False)
        if res.status_code in (301, 302, 303, 307, 308):
            location = str(res.headers.get("location") or "").strip()
            _best_effort_close(res)
            if not location:
                return None
            cur_url = urljoin(cur_url, location)
            continue
        return res
    return None


def _should_try_douban_mirror(res: requests.Response) -> bool:
    if res.status_code in (403, 418, 429, 502, 503):
        return True
    if 200 <= res.status_code < 400:
        ct = str(res.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        return "html" in ct
    return False


def _safe_fetch_image(
    session: requests.Session,
    url: str,
    headers: dict[str, str] | None = None,
) -> requests.Response | None:
    """安全拉取豆瓣图片；遇 img9 等节点返回 EdgeOne HTML WAF 或 403/429 时自动回退 img1/2/3 镜像域。"""
    candidates = _douban_mirror_candidate_urls(url)
    res = _safe_fetch_image_single(session, candidates[0], headers=headers)
    if res is None or len(candidates) <= 1 or not _should_try_douban_mirror(res):
        return res
    last_res = res
    for mirror_url in candidates[1:]:
        try:
            cand_res = _safe_fetch_image_single(session, mirror_url, headers=headers)
        except requests.RequestException as exc:
            logger.debug("proxy_image mirror fallback failed url=%s err=%s", mirror_url, exc)
            continue
        if cand_res is None:
            continue
        if 200 <= cand_res.status_code < 400 and _is_image_content_type(cand_res.headers.get("content-type")):
            _best_effort_close(last_res)
            return cand_res
        _best_effort_close(last_res)
        last_res = cand_res
    return last_res


def _now_ts() -> int:
    return int(time.time())


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _safe_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        logger.debug("proxy_image_cache parse int skipped value=%r: %s", value, exc)
        return None


def _is_image_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    ct = str(content_type).split(";", 1)[0].strip().lower()
    if not ct.startswith("image/"):
        return False
    # v2.38.2 P3-4: 禁止 SVG（防止可执行脚本嵌入）
    if "svg" in ct:
        return False
    return True


def resolve_proxy_image_cache_dir(*, app_data_dir: str, database_url: str, explicit_dir: str | None) -> str:
    if explicit_dir and str(explicit_dir).strip():
        return str(explicit_dir).strip()
    if database_url.startswith("sqlite") and "///" in database_url:
        path = database_url.split("///", 1)[1]
        directory = os.path.dirname(path) or "./data"
        return os.path.join(directory, "cache", "proxy_image")
    return os.path.join(app_data_dir, "cache", "proxy_image")


def ensure_dir(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)  # media-fs-perm: allowed-private-data
        return True
    except OSError as exc:
        logger.debug("proxy_image_cache ensure_dir failed path=%s: %s", path, exc)
        return False


def _get_lock(key: str) -> threading.Lock:
    idx = int(key[:4], 16) % _SHARD_LOCK_COUNT if len(key) >= 4 else 0
    return _SHARD_LOCKS[idx]


def _paths_for_url(cache_dir: str, url: str) -> tuple[str, str, str, str]:
    key = _sha256_hex(url)
    shard = key[:2]
    shard_dir = os.path.join(cache_dir, shard)
    meta_path = os.path.join(shard_dir, f"{key}.json")
    bin_path = os.path.join(shard_dir, f"{key}.bin")
    return key, shard_dir, meta_path, bin_path


def _read_meta(meta_path: str) -> dict | None:
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        return None
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("proxy_image_cache read meta failed: %s", exc)
        return None


def _is_fresh(meta: dict) -> bool:
    expires_at = meta.get("expires_at")
    if not isinstance(expires_at, int):
        return False
    return expires_at > _now_ts()


def _format_etag(etag_hex: str) -> str:
    return f"\"{etag_hex}\""


def _if_none_match_hit(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    raw = str(if_none_match).strip()
    if not raw:
        return False
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if "*" in parts:
        return True
    if etag in parts:
        return True
    etag_unquoted = etag.strip("\"")
    return any(p.strip("\"") == etag_unquoted for p in parts)


def try_build_cached_response(
    *,
    cfg: ProxyImageCacheConfig,
    url: str,
    if_none_match: str | None,
    cache_control: str,
) -> tuple[Response | None, str]:
    if not cfg.enabled:
        return None, "BYPASS"

    key, shard_dir, meta_path, bin_path = _paths_for_url(cfg.cache_dir, url)
    if not os.path.exists(meta_path) or not os.path.exists(bin_path):
        return None, "MISS"

    meta = _read_meta(meta_path)
    if not meta or not _is_fresh(meta):
        _best_effort_delete(meta_path, bin_path)
        return None, "MISS"

    content_type = str(meta.get("content_type") or "image/jpeg")
    if not _is_image_content_type(content_type):
        _best_effort_delete(meta_path, bin_path)
        return None, "MISS"
    etag_hex = str(meta.get("etag") or key)
    etag = _format_etag(etag_hex)

    headers = {
        "Cache-Control": cache_control,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }

    if _if_none_match_hit(if_none_match, etag):
        headers["X-Proxy-Cache"] = "HIT-304"
        return Response(status_code=304, headers=headers), "HIT-304"

    headers["X-Proxy-Cache"] = "HIT"
    return FileResponse(path=bin_path, media_type=content_type, headers=headers), "HIT"


def fetch_store_and_build_response(
    *,
    cfg: ProxyImageCacheConfig,
    session: requests.Session,
    url: str,
    cache_control: str,
    headers: dict[str, str] | None = None,
) -> tuple[Response, str]:
    max_bytes = int(cfg.max_file_bytes or 0) if int(cfg.max_file_bytes or 0) > 0 else _DEFAULT_MAX_IMAGE_BYTES
    if not cfg.enabled:
        return _bypass_stream(session=session, url=url, cache_control=cache_control, headers=headers, max_bytes=max_bytes), "BYPASS"

    key, shard_dir, meta_path, bin_path = _paths_for_url(cfg.cache_dir, url)
    if not ensure_dir(shard_dir):
        return _bypass_stream(session=session, url=url, cache_control=cache_control, headers=headers, max_bytes=max_bytes), "BYPASS"

    lock = _get_lock(key)
    with lock:
        cached, state = try_build_cached_response(cfg=cfg, url=url, if_none_match=None, cache_control=cache_control)
        if cached is not None:
            cached.headers["X-Proxy-Cache"] = "HIT"
            return cached, "HIT"

        res = _safe_fetch_image(session, url, headers=headers)
        if res is None:
            return Response(status_code=400), "BLOCKED"
        try:
            res.raise_for_status()
            content_type = res.headers.get("content-type") or "image/jpeg"
            if not _is_image_content_type(content_type):
                return Response(status_code=415), "BLOCKED"
            content_length = _safe_int(res.headers.get("content-length"))
            if content_length is not None and content_length > max_bytes:
                return Response(status_code=413), "TOO_LARGE"

            tmp_path = os.path.join(shard_dir, f"{key}.{uuid.uuid4().hex}.tmp")
            hasher = hashlib.sha256()
            written = 0
            try:
                with open(tmp_path, "wb") as f:  # media-fs-perm: allowed-private-data
                    for chunk in res.iter_content(chunk_size=8192):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > max_bytes:
                            _best_effort_delete(tmp_path, tmp_path)
                            return Response(status_code=413), "TOO_LARGE"
                        hasher.update(chunk)
                        f.write(chunk)
            except OSError:
                _best_effort_delete(tmp_path, tmp_path)
                return Response(status_code=502), "ERROR"

            etag_hex = hasher.hexdigest()
            os.replace(tmp_path, bin_path)
            meta = {
                "url": url,
                "content_type": content_type,
                "etag": etag_hex,
                "size": written,
                "created_at": _now_ts(),
                "expires_at": _now_ts() + max(int(cfg.ttl_seconds), 1),
            }
            try:
                _atomic_write_json(meta_path, meta)
                _enforce_total_size_limit(cfg=cfg)
            except OSError as exc:
                logger.debug("proxy_image_cache write meta/enforce limit skipped: %s", exc)
            resp_headers = {
                "Cache-Control": cache_control,
                "ETag": _format_etag(etag_hex),
                "X-Proxy-Cache": "MISS",
                "X-Content-Type-Options": "nosniff",
            }
            return FileResponse(path=bin_path, media_type=content_type, headers=resp_headers), "MISS"
        finally:
            _best_effort_close(res)
            if "tmp_path" in locals():
                _best_effort_delete(tmp_path, tmp_path)


def _atomic_write_json(path: str, data: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        ensure_dir(directory)
    tmp_path = f"{path}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    with open(tmp_path, "w", encoding="utf-8") as f:  # media-fs-perm: allowed-private-data
        f.write(payload)
    os.replace(tmp_path, path)


def _best_effort_close(res: requests.Response) -> None:
    try:
        res.close()
    except Exception as exc:
        logger.debug("proxy_image_cache close response skipped: %s", exc)
        return


def _best_effort_delete(path_a: str, path_b: str) -> None:
    for p in {path_a, path_b}:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError as exc:
            logger.debug("proxy_image_cache delete skipped path=%s: %s", p, exc)
            continue


def _bypass_stream(
    *,
    session: requests.Session,
    url: str,
    cache_control: str,
    headers: dict[str, str] | None = None,
    max_bytes: int = _DEFAULT_MAX_IMAGE_BYTES,
) -> Response:
    res = _safe_fetch_image(session, url, headers=headers)
    if res is None:
        return Response(status_code=400)
    try:
        res.raise_for_status()
    except Exception:
        _best_effort_close(res)
        raise
    content_type = res.headers.get("content-type") or "image/jpeg"
    if not _is_image_content_type(content_type):
        _best_effort_close(res)
        return Response(status_code=415)
    content_length = _safe_int(res.headers.get("content-length"))
    if content_length is not None and content_length > max_bytes:
        _best_effort_close(res)
        return Response(status_code=413)
    return _bypass_stream_res(res=res, content_type=content_type, cache_control=cache_control, max_bytes=max_bytes)


def _bypass_stream_res(
    *,
    res: requests.Response,
    content_type: str,
    cache_control: str,
    max_bytes: int = _DEFAULT_MAX_IMAGE_BYTES,
) -> Response:
    def iterator():
        sent = 0
        for chunk in res.iter_content(chunk_size=8192):
            if not chunk:
                continue
            sent += len(chunk)
            if max_bytes > 0 and sent > max_bytes:
                break
            yield chunk

    return StreamingResponse(
        iterator(),
        media_type=content_type,
        headers={"Cache-Control": cache_control, "X-Proxy-Cache": "BYPASS", "X-Content-Type-Options": "nosniff"},
        background=BackgroundTask(res.close),
    )


def _enforce_total_size_limit(*, cfg: ProxyImageCacheConfig) -> None:
    max_total = int(cfg.max_total_bytes or 0)
    if max_total <= 0:
        return
    root = cfg.cache_dir
    if not os.path.isdir(root):
        return

    items: list[tuple[int, str, str, int]] = []
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if not name.endswith(".json"):
                continue
            meta_path = os.path.join(dirpath, name)
            bin_path = meta_path[:-5] + ".bin"
            try:
                st = os.stat(bin_path)
            except OSError:
                _best_effort_delete(meta_path, bin_path)
                continue
            meta = _read_meta(meta_path) or {}
            created_at = meta.get("created_at")
            created = int(created_at) if isinstance(created_at, int) else int(st.st_mtime)
            size = int(st.st_size)
            total += size
            items.append((created, meta_path, bin_path, size))

    if total <= max_total:
        return

    items.sort(key=lambda x: x[0])
    for _created, meta_path, bin_path, size in items:
        _best_effort_delete(meta_path, bin_path)
        total -= size
        if total <= max_total:
            break


def scan_proxy_image_cache_stats(*, cfg: ProxyImageCacheConfig) -> tuple[int, int, int]:
    root = str(cfg.cache_dir or "").strip()
    if not root or not os.path.isdir(root):
        return (0, 0, 0)

    total_files = 0
    total_bytes = 0
    stale_files = 0
    now = _now_ts()

    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if not name.endswith(".json"):
                continue
            meta_path = os.path.join(dirpath, name)
            bin_path = meta_path[:-5] + ".bin"
            try:
                st = os.stat(bin_path)
            except OSError:
                _best_effort_delete(meta_path, bin_path)
                continue

            meta = _read_meta(meta_path) or {}
            expires_at = meta.get("expires_at")
            if isinstance(expires_at, int) and expires_at <= now:
                stale_files += 1

            total_files += 1
            total_bytes += int(st.st_size or 0)

    return (int(total_files), int(total_bytes), int(stale_files))


def purge_expired_proxy_image_cache(*, cfg: ProxyImageCacheConfig) -> tuple[int, int]:
    root = str(cfg.cache_dir or "").strip()
    if not root or not os.path.isdir(root):
        return (0, 0)

    deleted_files = 0
    deleted_bytes = 0
    now = _now_ts()

    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if not name.endswith(".json"):
                continue
            meta_path = os.path.join(dirpath, name)
            bin_path = meta_path[:-5] + ".bin"
            meta = _read_meta(meta_path) or {}
            expires_at = meta.get("expires_at")
            if not isinstance(expires_at, int) or expires_at > now:
                continue
            try:
                st = os.stat(bin_path)
                deleted_bytes += int(st.st_size or 0)
            except OSError as exc:
                logger.debug("proxy_image_cache stat bin_path skipped path=%s: %s", bin_path, exc)
            _best_effort_delete(meta_path, bin_path)
            deleted_files += 1

    return (int(deleted_files), int(deleted_bytes))


def clear_proxy_image_cache(*, cfg: ProxyImageCacheConfig) -> tuple[int, int]:
    root = str(cfg.cache_dir or "").strip()
    if not root or not os.path.isdir(root):
        return (0, 0)

    deleted_files = 0
    deleted_bytes = 0

    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if not name.endswith(".json"):
                continue
            meta_path = os.path.join(dirpath, name)
            bin_path = meta_path[:-5] + ".bin"
            try:
                st = os.stat(bin_path)
                deleted_bytes += int(st.st_size or 0)
            except OSError as exc:
                logger.debug("proxy_image_cache stat bin_path skipped path=%s: %s", bin_path, exc)
            _best_effort_delete(meta_path, bin_path)
            deleted_files += 1

    return (int(deleted_files), int(deleted_bytes))
