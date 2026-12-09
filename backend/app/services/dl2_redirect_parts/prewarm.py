"""自研 `/dl2/` 异步限速预热与播放时自动预热同目录下一集。"""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Iterable

import requests

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl2_redirect_parts.primitives import (
    DL2_DRIVE_SPECS,
    DL2_SUPPORTED,
    _STRM_DL_RE,
    get_dl2_prewarm_limit,
    is_dl2_enabled,
    is_dl2_prewarm_enabled,
)

logger = logging.getLogger(__name__)

_NEXT_EP_LOCK = threading.Lock()
_NEXT_EP_RECENT: OrderedDict[tuple[str, str, str, str], float] = OrderedDict()
_NEXT_EP_MAX = 512
_HEAD_PREFETCH_LOCK = threading.Lock()
_HEAD_PREFETCH_DRIVES = frozenset({"quark", "uc", "guangya"})
_HEAD_PREFETCH_BYTES = 2 * 1024 * 1024  # 2 MiB 片头预取
_HEAD_PREFETCH_CR_RE = re.compile(r"^bytes\s+0-(\d+)/(\d+)$", re.IGNORECASE)
_HEAD_PREFETCH_FORBIDDEN_CT = frozenset({"application/json", "application/xml", "text/xml", "application/xhtml+xml"})
_VIDEO_EXT_SET = frozenset({".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".flv", ".webm", ".wmv", ".mpg", ".mpeg", ".rmvb", ".iso"})
_NAT_SPLIT_RE = re.compile(r"(\d+)")


def _format_exc(exc: Exception) -> str:
    msg = str(exc or "").strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__

def extract_dl2_prewarm_targets(
    urls: Iterable[str],
    *,
    limit: int | None = None,
    include_ua_bound: bool = False,
) -> list[tuple[str, str]]:
    """从 `.strm` 内容 URL 列表中提取受支持真 302 驱动的 (drive, rel_path) 去重清单。

    v2.37.1: 默认跳过强 UA 绑定网盘（如 115 `ua_bound=True`），避免后台合成 UA 高频刷 `downurl`
    既无法被真实播放器命中、又消耗直链额度触发风控。
    """
    cap = max(1, int(limit if limit is not None else get_dl2_prewarm_limit()))
    targets: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_url in urls:
        text = str(raw_url or "").strip()
        if not text:
            continue
        m = _STRM_DL_RE.search(text)
        if not m:
            continue
        drive = m.group(1).strip().lower()
        spec = DL2_DRIVE_SPECS.get(drive)
        if spec is None:
            continue
        if spec.ua_bound and not include_ua_bound:
            continue
        # /dl/<proxy_drive>/ 未走 /dl2/ 时不预热；显式 /dl2/<drive>/ 或真 302 驱动均参与预热
        if spec.mode == "proxy" and "/dl2/" not in text:
            continue
        rel_path = m.group(2).strip().lstrip("/")
        if not rel_path:
            continue
        key = (drive, rel_path)
        if key in seen:
            continue
        seen.add(key)
        targets.append(key)
        if len(targets) >= cap:
            break
    return targets


def prewarm_dl2_targets_sync(
    targets: list[tuple[str, str]],
    *,
    db_session_factory: Callable[[], Session] | None = None,
    pacing_seconds: float = 0.2,
    max_workers: int = 2,
) -> int:
    """同步执行一批预热目标（并发 <= 2、间隔 200ms，失败仅 debug 日志），供后台线程与单测复用。"""
    if not targets or not is_dl2_enabled() or not is_dl2_prewarm_enabled():
        return 0
    if db_session_factory is None:
        from app.db.session import SessionLocal

        db_session_factory = SessionLocal

    warmed = 0
    warmed_lock = threading.Lock()

    def _warm_one(item: tuple[str, str]) -> None:
        nonlocal warmed
        drive_key, raw_path = item
        bind_obj: Any = None
        db = db_session_factory()
        try:
            bind_obj = db.get_bind()
        finally:
            try:
                db.close()
            except Exception as close_exc:
                logger.debug("dl2 预热关闭探针会话失败: %s", close_exc)
        try:
            from app.services import dl2_redirect as _dl2

            # M-10: 通过 resolve_for_redirect_in_fresh_session 短会话解耦，严禁预热线程持 DB 会话跨云端 HTTP
            _, state, _, _ = _dl2.resolve_for_redirect_in_fresh_session(
                bind_obj,
                drive_key,
                raw_path,
                nocache=False,
                is_head=False,
                from_prewarm=True,
            )
            if state == "prewarm":
                with warmed_lock:
                    warmed += 1
        except Exception as exc:
            logger.debug("dl2 预热跳过 drive=%s path=%s err=%s", drive_key, raw_path[:120], _format_exc(exc))

    workers = max(1, min(int(max_workers or 2), 2))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dl2-prewarm") as pool:
        futures = []
        for idx, item in enumerate(targets):
            futures.append(pool.submit(_warm_one, item))
            if pacing_seconds > 0 and idx < len(targets) - 1:
                time.sleep(pacing_seconds)
        for fut in futures:
            try:
                fut.result(timeout=35.0)
            except Exception as exc:
                logger.debug("dl2 预热任务异常: %s", _format_exc(exc))
    return warmed


def prewarm_dl2_urls_async(
    urls: Iterable[str],
    *,
    trigger: str = "strm",
    force_in_testing: bool = False,
) -> int:
    """v2.21 R2-136 ③ / v2.50.0 P0：`.strm` 写入完成后异步限速预热 `/dl2/` 缓存（统一走 PostIngestPipeline / BackgroundJobManager）。"""
    from app.services import dl2_redirect as _dl2

    if not is_dl2_enabled() or not is_dl2_prewarm_enabled():
        return 0
    if os.getenv("XXM_TESTING") == "1" and not force_in_testing:
        return 0
    url_list = [str(u or "").strip() for u in urls if str(u or "").strip()]
    targets = extract_dl2_prewarm_targets(url_list)
    if not targets:
        return 0
    with _dl2._PREWARM_INFLIGHT_LOCK:
        if _dl2._PREWARM_INFLIGHT:
            logger.debug("dl2 异步预热已有在途批次，跳过重叠触发 trigger=%s targets=%d", trigger, len(targets))
            return 0
        if force_in_testing:
            _dl2._PREWARM_INFLIGHT = True

    if force_in_testing:
        def _runner() -> None:
            try:
                cnt = prewarm_dl2_targets_sync(targets, pacing_seconds=0.45, max_workers=1)
                logger.debug("dl2 异步预热完成 trigger=%s targets=%d warmed=%d", trigger, len(targets), cnt)
            except Exception as exc:
                logger.debug("dl2 异步预热异常 trigger=%s err=%s", trigger, _format_exc(exc))
            finally:
                with _dl2._PREWARM_INFLIGHT_LOCK:
                    _dl2._PREWARM_INFLIGHT = False

        try:
            from app.services.background_jobs import background_job_manager

            submit_ephemeral = getattr(background_job_manager, "submit_ephemeral", None)
            if callable(submit_ephemeral):
                submit_ephemeral(_runner, name=f"dl2-prewarm:{trigger}")
            else:
                background_job_manager.submit(
                    "dl2_prewarm",
                    lambda _ctx: _runner(),
                    name=f"dl2-prewarm:{trigger}",
                    max_concurrency=1,
                    stoppable=False,
                )
        except Exception as exc:
            with _dl2._PREWARM_INFLIGHT_LOCK:
                _dl2._PREWARM_INFLIGHT = False
            logger.debug("dl2 异步预热投递失败 trigger=%s err=%s", trigger, _format_exc(exc))
            return 0
        return len(targets)

    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

    res = post_ingest_pipeline.enqueue(
        PostIngestRequest(
            account_id=0,
            storage_kind="cloud",
            trigger=trigger,
            want_strm=False,
            want_sidecar=False,
            want_nfo=False,
            want_media_refresh=False,
            want_cas=False,
            want_prewarm=True,
            prewarm_urls=url_list,
            force_prewarm_in_testing=bool(force_in_testing),
        )
    )
    return len(targets) if (res or {}).get("queued") else 0




def _natural_key(text: str) -> tuple[Any, ...]:
    return tuple(int(tok) if tok.isdigit() else tok.casefold() for tok in _NAT_SPLIT_RE.split(str(text or "")))


def find_next_episode_path(db: Session, *, account_id: int, drive_key: str, clean_path: str) -> str | None:
    """v2.31.0: 从 lsdir 缓存查找同目录下的下一集视频路径（自然排序），用于播放时零阻塞预热下一集。"""
    if account_id <= 0 or "/" not in clean_path:
        return None
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        return None
    from app.services import dl2_redirect as _dl2
    candidates = _dl2._candidate_drive_paths(account, clean_path)
    matched_full: str | None = None
    matched_prefix = ""
    for cand in candidates:
        row = db.execute(
            select(DriveAccountLsdirCache.full_path).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == cand,
                DriveAccountLsdirCache.is_dir.is_(False),
            )
        ).first()
        if row is not None:
            matched_full = str(row[0])
            suffix = f"/{clean_path.lstrip('/')}"
            if matched_full.endswith(suffix):
                matched_prefix = matched_full[: len(matched_full) - len(suffix)]
            break
    if not matched_full or "/" not in matched_full:
        return None
    parent_dir = matched_full.rsplit("/", 1)[0]
    if not parent_dir:
        return None
    from app.services.drive_account_lsdir_cache import _escape_like

    prefix_like = f"{_escape_like(parent_dir)}/%"
    sibling_rows = db.execute(
        select(DriveAccountLsdirCache.full_path).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
            DriveAccountLsdirCache.full_path.like(prefix_like, escape="\\"),
        )
    ).scalars().all()
    direct_videos: list[str] = []
    base_len = len(parent_dir) + 1
    for fp in sibling_rows:
        s = str(fp or "")
        tail = s[base_len:]
        if not tail or "/" in tail:
            continue
        dot = tail.rfind(".")
        ext = tail[dot:].lower() if dot >= 0 else ""
        if ext in _VIDEO_EXT_SET:
            direct_videos.append(s)
    if len(direct_videos) < 2:
        return None
    direct_videos.sort(key=_natural_key)
    if matched_full not in direct_videos:
        return None
    idx = direct_videos.index(matched_full)
    if idx + 1 >= len(direct_videos):
        return None
    nxt_full = direct_videos[idx + 1]
    if matched_prefix and nxt_full.startswith(f"{matched_prefix}/"):
        return nxt_full[len(matched_prefix) + 1 :].lstrip("/")
    return nxt_full.lstrip("/")


def _prefetch_proxy_drive_head_2mb(
    drive_key: str,
    clean_path: str,
    link: Any,
) -> bool:
    """为夸克/UC/光鸭下一集预热追加单并发低优 2 MiB 片头预取，写入 playback_accel 磁盘片头缓存。"""
    if drive_key not in _HEAD_PREFETCH_DRIVES or link is None:
        return False
    url = str(getattr(link, "url", "") or "").strip()
    if not url:
        return False
    from app.services import dl2_redirect as _dl2

    if _dl2.is_streaming_direct_link(link):
        return False
    if not _HEAD_PREFETCH_LOCK.acquire(blocking=False):
        return False
    resp = None
    sess = None
    try:
        from app.core.net_safety import validate_outbound_url
        from app.extensions.runtime.drive_op import PRIORITY_BACKGROUND, drive_op_priority
        from app.services import playback_accel

        accel_cfg = playback_accel.get_cached_accel_config_fast()
        if not accel_cfg.get("head_cache_enabled", True):
            return False

        fid = str(getattr(link, "fid", "") or "").strip()
        known_size = int(getattr(link, "size", 0) or 0)
        end_byte = _HEAD_PREFETCH_BYTES - 1
        if known_size > 0:
            end_byte = min(end_byte, known_size - 1)
            existing = playback_accel.get_head_chunk_slice(
                clean_path,
                0,
                end_byte,
                drive_key=drive_key,
                fid=fid,
                file_size=known_size,
            )
            if existing is not None:
                return True

        proxy_url = str(getattr(link, "proxy_url", "") or "").strip()
        req_proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {"http": None, "https": None}

        with drive_op_priority(PRIORITY_BACKGROUND):
            validate_outbound_url(url, allow_private_networks=False, allow_loopback=False)
            headers = {k: v for k, v in (getattr(link, "upstream_headers", ()) or ()) if k and v}
            headers["Range"] = f"bytes=0-{end_byte}"
            # M-7: 使用独立无 Cookie 持久化 Session 避免跨账号污染与并发竞争，同时透传 link.proxy_url
            sess = requests.Session()
            sess.trust_env = False
            resp = sess.get(
                url,
                headers=headers,
                proxies=req_proxies,
                allow_redirects=False,
                stream=True,
                timeout=(4.0, 12.0),
            )
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code not in (200, 206):
                return False
            ct_low = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ct_low and (ct_low.startswith("text/") or ct_low in _HEAD_PREFETCH_FORBIDDEN_CT):
                return False

            total_size = known_size
            if status_code == 206:
                cr = str(resp.headers.get("Content-Range") or "").strip()
                m_cr = _HEAD_PREFETCH_CR_RE.match(cr)
                if m_cr is None:
                    return False
                parsed_total = int(m_cr.group(2))
                if parsed_total <= 0:
                    return False
                total_size = parsed_total
            else:
                cl = str(resp.headers.get("Content-Length") or "").strip()
                if cl.isdigit() and int(cl) > 0:
                    total_size = int(cl)
                if total_size <= 0:
                    return False

            expected_len = min(_HEAD_PREFETCH_BYTES, total_size)
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=131072):
                if not chunk:
                    continue
                remain = expected_len - len(buf)
                if remain <= 0:
                    break
                buf.extend(chunk[:remain])
                if len(buf) >= expected_len:
                    break
            if len(buf) == expected_len and total_size > 0:
                playback_accel.put_head_chunk(
                    clean_path,
                    bytes(buf),
                    max_total_mb=int(accel_cfg.get("head_cache_max_total_mb") or 512),
                    drive_key=drive_key,
                    fid=fid,
                    file_size=total_size,
                )
                return True
            return False
    except Exception as exc:
        logger.debug("dl2 下一集 2MiB 片头预取跳过 drive=%s path=%s err=%s", drive_key, clean_path[:80], _format_exc(exc))
        return False
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception as close_exc:
                logger.debug("dl2 head prefetch close skipped: %s", close_exc)
        if sess is not None:
            try:
                sess.close()
            except Exception as sess_exc:
                logger.debug("dl2 head prefetch session close skipped: %s", sess_exc)
        _HEAD_PREFETCH_LOCK.release()


def schedule_next_episode_prewarm(
    *,
    drive_key: str,
    clean_path: str,
    account_id: int,
    user_agent: str = "",
    quality: str = "",
    client_ip: str = "",
    force_in_testing: bool = False,
) -> bool:
    """v2.31.0 / v2.60.0 Stage 2: 播放当前集时异步预热同目录下一集直链（屏蔽探针 UA、UA 分桶去重、透传 strict_account_id/client_ip、夸克/UC/光鸭 2MiB 片头预取）。"""
    if (os.getenv("XXM_TESTING") == "1" and not force_in_testing) or not is_dl2_enabled() or not is_dl2_prewarm_enabled():
        return False
    if account_id <= 0 or drive_key not in DL2_SUPPORTED:
        return False
    from app.extensions.runtime.drive_op import is_media_scanner_probe_ua

    ua_norm = str(user_agent or "").strip()
    if is_media_scanner_probe_ua(ua_norm):
        return False
    ua_bucket = hashlib.sha1(ua_norm.encode("utf-8", errors="ignore")).hexdigest()[:12] if ua_norm else "default"
    now = time.monotonic()
    key = (drive_key, clean_path, str(quality or "").strip().lower(), ua_bucket)
    with _NEXT_EP_LOCK:
        last = _NEXT_EP_RECENT.get(key)
        if last is not None and (now - last) < 120.0:
            return False
        _NEXT_EP_RECENT[key] = now
        _NEXT_EP_RECENT.move_to_end(key)
        cutoff = now - 300.0
        while _NEXT_EP_RECENT:
            _oldest_k, oldest_ts = next(iter(_NEXT_EP_RECENT.items()))
            if len(_NEXT_EP_RECENT) > _NEXT_EP_MAX or oldest_ts < cutoff:
                _NEXT_EP_RECENT.popitem(last=False)
            else:
                break

    eff_client_ip = str(client_ip or "").strip()

    def _worker() -> None:
        from app.db.session import SessionLocal, engine as db_engine

        nxt_path: str | None = None
        bind_obj: Any = db_engine
        db = SessionLocal()
        try:
            bind_obj = db.get_bind() or db_engine
            nxt_path = find_next_episode_path(db, account_id=account_id, drive_key=drive_key, clean_path=clean_path)
        except Exception as exc:
            logger.debug("dl2 下一集查找跳过 drive=%s cur=%s err=%s", drive_key, clean_path[:80], _format_exc(exc))
            return
        finally:
            try:
                db.close()
            except Exception as close_exc:
                logger.debug("dl2 下一集预热关闭会话失败: %s", close_exc)
        if not nxt_path:
            return
        try:
            from app.services import dl2_redirect as _dl2

            # M-10 / v2.60.0: 短会话解耦解析直链，显式透传 strict_account_id 与 client_ip
            nxt_link, _, _, _ = _dl2.resolve_for_redirect_in_fresh_session(
                bind_obj,
                drive_key,
                nxt_path,
                user_agent=ua_norm,
                client_ip=eff_client_ip,
                nocache=False,
                is_head=False,
                strict_account_id=int(account_id),
                from_prewarm=True,
                quality=quality,
            )
            logger.debug("dl2 下一集自动预热成功 drive=%s cur=%s next=%s", drive_key, clean_path[:80], nxt_path[:80])
            if drive_key in _HEAD_PREFETCH_DRIVES and nxt_link is not None:
                _prefetch_proxy_drive_head_2mb(drive_key, nxt_path, nxt_link)
        except Exception as exc:
            logger.debug("dl2 下一集自动预热跳过 drive=%s cur=%s err=%s", drive_key, clean_path[:80], _format_exc(exc))

    from app.services.background_jobs import background_job_manager

    background_job_manager.submit_ephemeral(_worker, name="dl2-next-ep-prewarm")
    return True
