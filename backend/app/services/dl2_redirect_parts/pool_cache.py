"""v2.54.0: 302 播放面高并发基础原语——独立播放线程池、异步探针护盾、预解密账号快照与批量路径元数据缓存。

解决 20–50 个 115/123 账号 + 30–50 峰值并发播放场景下的核心瓶颈：
1. 替代 Python 默认 `asyncio.to_thread` 微型线程池（4 核仅 8 线程），提供可配独立有界播放线程池（默认 64 线程）；
2. 将 Emby `ffprobe`/`Lavf` 探针并发限流前置到 asyncio 层，彻底杜绝探针占满同步工作线程与 DB 连接池；
3. 预解密账号快照（TTL 30s + 按账号精准失效）消除每次热请求重复执行 100–150 次 Fernet 解密；
4. 将 50 次逐账号 `lsdir_cache` SQL 查表合并为 1 条 `IN (...)` 批量索引查询并加 20s 进程内热缓存，实现真正的 0-DB 热命中快路径。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import logging
import os
import re
import threading
import time
from typing import Any, Callable, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

logger = logging.getLogger(__name__)

T = TypeVar("T")

_EXECUTOR_LOCK = threading.Lock()
_PLAYBACK_EXECUTOR: ThreadPoolExecutor | None = None
_ASYNC_PROBE_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def get_dl2_playback_thread_count() -> int:
    raw = str(os.getenv("DL2_PLAYBACK_THREADS") or "").strip()
    if raw.isdigit():
        return max(16, min(256, int(raw)))
    return 64


def get_dl2_playback_executor() -> ThreadPoolExecutor:
    """获取独立有界 302 播放线程池（默认 64 线程，可由 DL2_PLAYBACK_THREADS 调整）。"""
    global _PLAYBACK_EXECUTOR
    with _EXECUTOR_LOCK:
        if _PLAYBACK_EXECUTOR is None:
            workers = get_dl2_playback_thread_count()
            _PLAYBACK_EXECUTOR = ThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix="dl2-play",
            )
            logger.info("dl2 dedicated playback executor initialized max_workers=%d", workers)
        return _PLAYBACK_EXECUTOR


async def run_in_dl2_playback_pool(fn: Callable[..., T], *args: Any) -> T:
    """将阻塞式 302 解析卸载到独立播放线程池，避免挤占 asyncio 默认小型线程池。"""
    loop = asyncio.get_running_loop()
    executor = get_dl2_playback_executor()
    if args:
        return await loop.run_in_executor(executor, lambda: fn(*args))
    return await loop.run_in_executor(executor, fn)


def _is_probe_user_agent(user_agent: str) -> bool:
    from app.extensions.runtime.drive_op import is_media_scanner_probe_ua

    return bool(is_media_scanner_probe_ua(user_agent))


def _get_loop_probe_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    lid = id(loop)
    sem = _ASYNC_PROBE_SEMAPHORES.get(lid)
    if sem is None:
        if len(_ASYNC_PROBE_SEMAPHORES) > 16:
            _ASYNC_PROBE_SEMAPHORES.clear()
        raw = str(os.getenv("DL2_PROBE_MAX_CONCURRENCY") or "").strip()
        cap = max(1, min(16, int(raw))) if raw.isdigit() else 2
        sem = asyncio.Semaphore(cap)
        _ASYNC_PROBE_SEMAPHORES[lid] = sem
    return sem


class _AsyncProbeGate:
    """在进入线程池/DB 会话之前，对 Emby ffprobe/Lavf 探针请求做异步信号量排队。"""

    def __init__(self, user_agent: str, *, is_head: bool = False) -> None:
        self._is_probe = bool(not is_head and _is_probe_user_agent(user_agent))
        self._sem: asyncio.Semaphore | None = None

    async def __aenter__(self) -> bool:
        if self._is_probe:
            self._sem = _get_loop_probe_semaphore()
            await self._sem.acquire()
        return self._is_probe

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._sem is not None:
            self._sem.release()
            self._sem = None


def async_probe_gate(user_agent: str, *, is_head: bool = False) -> _AsyncProbeGate:
    return _AsyncProbeGate(user_agent, is_head=is_head)


def validate_account_proxy_url(raw: str | None, *, resolve_dns: bool = False) -> str:
    """M-08: 委托 core.net_safety.validate_account_proxy_url 执行代理协议与 SSRF 校验。"""
    from app.core.net_safety import validate_account_proxy_url as _core_validate_account_proxy_url

    return _core_validate_account_proxy_url(raw, resolve_dns=resolve_dns)


def normalize_account_proxy_url(raw: str | None) -> str:
    """校验并规范化单账号独立出口代理 URL（非法或触发 SSRF 时降级返回空串，确保运行时安全）。"""
    from app.core.net_safety import normalize_account_proxy_url as _core_normalize_account_proxy_url

    return _core_normalize_account_proxy_url(raw)


_PROXY_MASK_RE = re.compile(r"^((?:https?|socks(?:4a?|5h?))://)([^/@]+)@", re.I)


def mask_proxy_url(raw: str | None) -> str:
    """脱敏代理 URL 中的账密凭据，统一四星 **** 对齐占位符识别，仅保留协议与主机端口。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return _PROXY_MASK_RE.sub(r"\1****@", text)


def _safe_float(val: Any, default: float = 0.0, *, lo: float = 0.0, hi: float = 100.0) -> float:
    if val in (None, ""):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def _safe_int(val: Any, default: int = 0, *, lo: int = 0, hi: int = 10_000_000) -> int:
    if val in (None, ""):
        return default
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


@dataclass(frozen=True)
class AccountPlayMeta:
    """预解密、只读、线程安全的 302 播放侧账号元数据快照（零 ORM 绑定、零重复 Fernet 解密）。"""

    id: int
    name: str
    drive_type: str
    enabled: bool
    is_default: bool
    priority: int
    dl2_weight: int
    dl2_max_qps: float
    dl2_daily_redirect_limit: int
    account_group: str
    proxy_url: str
    has_proxy: bool
    has_openapi: bool
    cache_base_paths: tuple[str, ...]
    strm_scan_base_paths: tuple[str, ...]
    runtime_config: dict[str, Any]
    runtime_cookie: str
    cookie_hash: str
    # 兼容直接读取 acc.config_json / acc.cookie 的存量路由或 helper
    config_json: str | None = None
    cookie: str | None = None


def build_account_play_meta(account: DriveAccount | AccountPlayMeta) -> AccountPlayMeta:
    if isinstance(account, AccountPlayMeta):
        return account
    from app.services.dl302_settings import (
        extract_dl302_cache_base_paths,
        extract_dl302_strm_scan_base_paths,
    )

    dt = str(getattr(account, "drive_type", "") or "").strip()
    raw_cfg_json = getattr(account, "config_json", None)
    raw_cookie = getattr(account, "cookie", None)
    runtime_config = AdapterRegistry.parse_config_json(dt, raw_cfg_json, raw_cookie)
    runtime_cookie = AdapterRegistry.serialize_config(dt, runtime_config)

    raw_weight = runtime_config.get("dl2_weight") if isinstance(runtime_config, dict) else None
    dl2_weight = 100 if raw_weight in (None, "") else _safe_int(raw_weight, 100, lo=0, hi=100)
    dl2_max_qps = _safe_float(runtime_config.get("dl2_max_qps") if isinstance(runtime_config, dict) else None, 0.0, lo=0.0, hi=50.0)
    dl2_daily_limit = _safe_int(
        runtime_config.get("dl2_daily_redirect_limit") if isinstance(runtime_config, dict) else None,
        0,
        lo=0,
        hi=1_000_000,
    )
    account_group = str((runtime_config.get("account_group") if isinstance(runtime_config, dict) else "") or "").strip()[:48]
    proxy_url = normalize_account_proxy_url(runtime_config.get("proxy_url") if isinstance(runtime_config, dict) else None)
    has_openapi = bool(
        isinstance(runtime_config, dict)
        and (
            str(runtime_config.get("open_access_token") or "").strip()
            or (
                str(runtime_config.get("open_client_id") or "").strip()
                and str(runtime_config.get("open_client_secret") or "").strip()
            )
        )
    )
    cache_bases = tuple(extract_dl302_cache_base_paths(account))
    strm_bases = tuple(extract_dl302_strm_scan_base_paths(account))
    c_src = str(runtime_config.get("cookie") or raw_cookie or "").strip() if isinstance(runtime_config, dict) else str(raw_cookie or "").strip()
    cookie_hash = hashlib.sha256(c_src.encode("utf-8", errors="ignore")).hexdigest()[:12] if c_src else ""

    return AccountPlayMeta(
        id=int(getattr(account, "id", 0) or 0),
        name=str(getattr(account, "name", "") or ""),
        drive_type=dt,
        enabled=bool(getattr(account, "enabled", True)),
        is_default=bool(getattr(account, "is_default", False)),
        priority=int(getattr(account, "priority", 100) or 100),
        dl2_weight=dl2_weight,
        dl2_max_qps=dl2_max_qps,
        dl2_daily_redirect_limit=dl2_daily_limit,
        account_group=account_group,
        proxy_url=proxy_url,
        has_proxy=bool(proxy_url),
        has_openapi=has_openapi,
        cache_base_paths=cache_bases,
        strm_scan_base_paths=strm_bases,
        runtime_config=runtime_config,
        runtime_cookie=runtime_cookie,
        cookie_hash=cookie_hash,
        config_json=None,
        cookie=None,
    )


def candidate_drive_paths_from_meta(meta: AccountPlayMeta, clean_path: str) -> list[str]:
    direct = f"/{clean_path.lstrip('/')}"
    candidates = [direct]
    seen = {direct}
    for base in (*meta.cache_base_paths, *meta.strm_scan_base_paths):
        b = str(base or "").rstrip("/")
        if b and b != "/" and not direct.startswith(f"{b}/") and direct != b:
            combined = f"{b}/{clean_path.lstrip('/')}"
            if combined not in seen:
                seen.add(combined)
                candidates.append(combined)
    return candidates


def _db_bind_key(db: Session | None) -> str:
    if db is None:
        return ""
    get_bind_fn = getattr(db, "get_bind", None)
    if not callable(get_bind_fn):
        return ""
    bind_obj = get_bind_fn()
    if bind_obj is None:
        return ""
    url_obj = getattr(bind_obj, "url", None)
    return str(url_obj) if url_obj is not None else str(id(bind_obj))


def _snapshot_cache_enabled() -> bool:
    if os.getenv("DL2_TEST_ENABLE_SNAPSHOT") == "1":
        return True
    return os.getenv("XXM_TESTING") != "1"


class _AccountSnapshotCache:
    """按 (bind_key, drive_type) 缓存预解密账号快照（默认 30s），支持单账号与按网盘精准失效。"""

    def __init__(self, ttl_seconds: float = 30.0) -> None:
        self._ttl = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        # (bind_key, drive_type) -> (expires_at, list[AccountPlayMeta])
        self._store: dict[tuple[str, str], tuple[float, list[AccountPlayMeta]]] = {}

    def get(self, bind_key: str, drive_type: str) -> list[AccountPlayMeta] | None:
        if not _snapshot_cache_enabled():
            return None
        key = (bind_key, str(drive_type or "").strip())
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            exp, items = entry
            if now >= exp:
                self._store.pop(key, None)
                return None
            return list(items)

    def put(self, bind_key: str, drive_type: str, items: list[AccountPlayMeta]) -> None:
        if not _snapshot_cache_enabled():
            return
        key = (bind_key, str(drive_type or "").strip())
        with self._lock:
            self._store[key] = (time.monotonic() + self._ttl, list(items))

    def invalidate(self, *, account_id: int | None = None, drive_type: str | None = None) -> None:
        dt = str(drive_type or "").strip()
        aid = int(account_id) if account_id is not None else None
        with self._lock:
            if aid is None and not dt:
                self._store.clear()
                return
            for key in list(self._store.keys()):
                _, k_dt = key
                if dt and k_dt == dt:
                    self._store.pop(key, None)
                    continue
                if aid is not None:
                    _, items = self._store[key]
                    if any(item.id == aid for item in items):
                        self._store.pop(key, None)


class _PathMetaTTLCache:
    """缓存 (bind_key, drive_type, clean_path) -> {account_id: (cands, fid, is_dir, size, pick_code)} 批量查表结果。"""

    def __init__(self, maxsize: int = 8192, ttl_seconds: float = 20.0) -> None:
        self._maxsize = max(64, int(maxsize))
        self._ttl = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._store: OrderedDict[
            tuple[str, str, str],
            tuple[float, dict[int, tuple[list[str], str | None, bool, int, str]]],
        ] = OrderedDict()

    def get(self, bind_key: str, drive_type: str, clean_path: str) -> dict[int, tuple[list[str], str | None, bool, int, str]] | None:
        if not _snapshot_cache_enabled():
            return None
        key = (bind_key, str(drive_type or "").strip(), clean_path)
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            exp, data = entry
            if now >= exp:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return dict(data)

    def put(
        self,
        bind_key: str,
        drive_type: str,
        clean_path: str,
        data: dict[int, tuple[list[str], str | None, bool, int, str]],
    ) -> None:
        if not _snapshot_cache_enabled():
            return
        key = (bind_key, str(drive_type or "").strip(), clean_path)
        with self._lock:
            self._store[key] = (time.monotonic() + self._ttl, dict(data))
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def evict_path(self, clean_path: str) -> None:
        with self._lock:
            for k in [k for k in self._store if k[2] == clean_path]:
                self._store.pop(k, None)

    def evict_account(self, account_id: int) -> None:
        aid = int(account_id or 0)
        if aid <= 0:
            return
        with self._lock:
            for k in [k for k, (_, d) in self._store.items() if aid in d]:
                self._store.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


dl2_account_snapshot = _AccountSnapshotCache(ttl_seconds=30.0)
dl2_path_meta_cache = _PathMetaTTLCache(maxsize=8192, ttl_seconds=20.0)


def lookup_cached_meta_batch(
    db: Session,
    metas: list[AccountPlayMeta],
    clean_path: str,
) -> dict[int, tuple[list[str], str | None, bool, int, str]]:
    """一次 IN (...) 索引查询批量拉取全部候选账号的路径元数据（替代 50 次 N+1 逐账号查询）。"""
    cands_by_aid: dict[int, list[str]] = {}
    all_aids: list[int] = []
    all_paths: set[str] = set()
    for meta in metas:
        aid = int(meta.id)
        cands = candidate_drive_paths_from_meta(meta, clean_path)
        cands_by_aid[aid] = cands
        all_aids.append(aid)
        all_paths.update(cands)

    out: dict[int, tuple[list[str], str | None, bool, int, str]] = {
        aid: (cands_by_aid[aid], None, False, 0, "") for aid in all_aids
    }
    if not all_aids or not all_paths:
        return out

    # 分片防 SQLite/MySQL 超大 IN 列表（每批最多 200 路径 × 200 账号）
    rows_by_pair: dict[tuple[int, str], tuple[str | None, bool, int, str]] = {}
    path_list = list(all_paths)
    for a_start in range(0, len(all_aids), 200):
        a_chunk = all_aids[a_start : a_start + 200]
        for p_start in range(0, len(path_list), 200):
            p_chunk = path_list[p_start : p_start + 200]
            rows = db.execute(
                select(
                    DriveAccountLsdirCache.account_id,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.fid,
                    DriveAccountLsdirCache.is_dir,
                    DriveAccountLsdirCache.size,
                    DriveAccountLsdirCache.pick_code,
                ).where(
                    DriveAccountLsdirCache.account_id.in_(a_chunk),
                    DriveAccountLsdirCache.full_path.in_(p_chunk),
                )
            ).all()
            for row_aid, row_path, fid, is_dir, size, pick_code in rows:
                rows_by_pair[(int(row_aid), str(row_path or ""))] = (
                    (str(fid).strip() if fid else None),
                    bool(is_dir),
                    int(size or 0),
                    str(pick_code or "").strip(),
                )

    for aid in all_aids:
        cands = cands_by_aid[aid]
        for cand_p in cands:
            hit = rows_by_pair.get((aid, cand_p))
            if hit is not None:
                out[aid] = (cands, hit[0], hit[1], hit[2], hit[3])
                break
    return out


def evict_account_adapter_everywhere(
    account_id: int,
    *,
    drive_type: str | None = None,
    account_name: str | None = None,
) -> None:
    """彻底驱逐单个账号的适配器缓存（含 dl2_adapter_cache + is_active=False + AdapterFactory），确保 401/403 真正重登。"""
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.services.dl2_redirect_parts.primitives import dl2_adapter_cache

    aid = int(account_id or 0)
    cached = dl2_adapter_cache.get(aid) if aid > 0 else None
    if aid > 0:
        dl2_adapter_cache.pop(aid)
    if cached is not None:
        try:
            setattr(cached, "is_active", False)
        except Exception as exc:
            logger.debug("reset adapter is_active failed aid=%s err=%s", aid, exc)
    dt = str(drive_type or "").strip() or None
    aname = str(account_name or "").strip() or None
    if dt or aname:
        AdapterFactory.clear_cache(drive_type=dt, account_name=aname)
    dl2_account_snapshot.invalidate(account_id=aid if aid > 0 else None, drive_type=dt)
