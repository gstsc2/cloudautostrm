"""v2.32.0: 自研纯 Python CAS 引擎（单遍流式多哈希 + fast_compute 哈希复用 + 跨盘原生秒传 + .cas 聚合清单生成）。

核心特性：
1. **零新增 Alembic 迁移、零主库锁竞争**：复用独立 WAL 模式 SQLite 存储库（`dl302.db`，兼容原有 `dl302_cas_tasks`/`dl302_cas_task_items` 字段，新增 `cas_hash_cache` 哈希复用表）；
2. **单遍流式多哈希**：通过自研 `/dl2/` 获取直链，1 MiB 分块单次流式并行算出 MD5 / SHA1 / SHA256 / pre_sha1(128KB) / pre_md5(128KB) / slice_md5(天翼 10MiB 分片聚合)，绝不将大视频落盘；
3. **秒级 `fast_compute` 复用**：命中 `cas_hash_cache`（同 `account_id + file_path + size` 或同 `file_id + size`）时跳过下载直接进入跨盘秒传与 `.cas` 输出；
4. **跨盘秒传探测 + 本地/云端 `.cas` 输出**：自动向其余已启用且支持秒传的网盘尝试零流量秒传，写入标准 JSON `.cas` 描述文件（落盘 `<APP_DATA_DIR>/cas_store/` 供 `/dl2/` 毫秒级多源故障转移播放，并对天翼账号同步上传至 `cas_root_dir`）；
5. **实时任务控制**：完整支持暂停（pause）、恢复（resume）、取消（cancel）、进度追踪与明细查询。
"""

from __future__ import annotations

from collections import OrderedDict
import contextlib
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable, Iterator
import uuid

import requests
from sqlalchemy import select

from app.core.errors import ApiError, bad_request, not_found
from app.core.settings import settings
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import cas_rapid_upload, cloud189_upload, dl2_redirect
from app.services.background_jobs import BackgroundJobExecutorProxy, background_job_manager
from app.services.account_write_coordinator import (
    AccountWriteBusyError,
    acquire_account_write,
    normalize_account_key,
)
from app.services.dl302_settings import (
    extract_dl302_cache_base_paths,
    extract_dl302_cas_base_paths,
    extract_dl302_strm_scan_base_paths,
    get_or_create_dl302_setting,
    load_dl302_config,
)

logger = logging.getLogger(__name__)

CAS_SCHEMA_VERSION = 1
_VIDEO_EXTS = frozenset({
    ".mp4", ".mkv", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".webm",
    ".flv", ".wmv", ".rmvb", ".rm", ".mpg", ".mpeg", ".vob", ".iso", ".ogv",
})
_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_CAS_WINDOW_BYTES = 8 * 1024 * 1024  # 8 MiB（与 D-7 反代满速窗口一致，避开夸克/UC 无终点 Range 100 KB/s 限速）
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_PRE_HASH_BYTES = 128 * 1024       # 128 KiB (115 pre_sha1 / pre_md5)
_CLOUD189_SLICE_BYTES = 10 * 1024 * 1024  # 10 MiB


def _iter_source_stream_chunks(
    source_url: str,
    source_headers: dict[str, str],
    *,
    drive_key: str,
    expected_size: int = 0,
    window_bytes: int = _CAS_WINDOW_BYTES,
    refresh_fn: Callable[[], tuple[str, dict[str, str]]] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> Iterator[bytes]:
    """按网盘模式拉取源文件字节流：proxy 盘（夸克/UC/光鸭）走 8 MiB 有界 Range 窗口，避开无终点限速并支持中途续链。"""
    spec = dl2_redirect.DL2_DRIVE_SPECS.get(str(drive_key or "").strip().lower())
    use_windowed = bool(spec is not None and spec.mode == "proxy" and window_bytes > 0)
    if not use_windowed:
        with requests.get(source_url, headers=source_headers, stream=True, timeout=(15.0, 60.0)) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"流式读取源文件失败：HTTP {resp.status_code}")
            for chunk in resp.iter_content(chunk_size=_STREAM_CHUNK_BYTES):
                if chunk:
                    yield chunk
        return

    cur_url = source_url
    cur_headers = dict(source_headers)
    cursor = 0
    total_size = int(expected_size or 0)
    with requests.Session() as sess:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("CAS 任务已取消")
            while pause_event is not None and pause_event.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("CAS 任务已取消")
                time.sleep(0.2)
            if total_size > 0 and cursor >= total_size:
                break

            win_end = cursor + window_bytes - 1
            if total_size > 0:
                win_end = min(win_end, total_size - 1)

            refreshed_once = False
            while True:
                req_hdrs = dict(cur_headers)
                req_hdrs["Range"] = f"bytes={cursor}-{win_end}"
                resp = sess.get(cur_url, headers=req_hdrs, stream=True, timeout=(15.0, 60.0))
                if resp.status_code in (401, 403, 412) and not refreshed_once and callable(refresh_fn):
                    resp.close()
                    refreshed_once = True
                    new_url, new_hdrs = refresh_fn()
                    if new_url:
                        cur_url = new_url
                        cur_headers = dict(new_hdrs)
                        continue
                break

            with resp:
                if resp.status_code == 416 and cursor > 0:
                    break
                if resp.status_code >= 400:
                    raise RuntimeError(f"流式读取源文件失败（窗口 {cursor}-{win_end}）：HTTP {resp.status_code}")
                if resp.status_code == 200:
                    # 上游忽略 Range 直接返回整文件：流完即结束
                    for chunk in resp.iter_content(chunk_size=_STREAM_CHUNK_BYTES):
                        if chunk:
                            yield chunk
                    break

                cr_match = _CONTENT_RANGE_RE.match(str(resp.headers.get("Content-Range") or "").strip())
                if cr_match and cr_match.group(3).isdigit():
                    total_size = int(cr_match.group(3))

                seg_bytes = 0
                for chunk in resp.iter_content(chunk_size=_STREAM_CHUNK_BYTES):
                    if chunk:
                        seg_bytes += len(chunk)
                        yield chunk
                if seg_bytes <= 0:
                    break
                cursor += seg_bytes

_RUNTIME_LOCK = threading.Lock()
_TASK_CONTROLS: dict[str, dict[str, threading.Event]] = {}


def _cas_proxy_meta_resolver(_fn: Any, args: tuple[Any, ...], _kwargs: dict[str, Any]) -> dict[str, Any]:
    if args and isinstance(args[0], str) and args[0].startswith("cas-"):
        tid = args[0]
        with _RUNTIME_LOCK:
            ctrl = _TASK_CONTROLS.get(tid)
        meta: dict[str, Any] = {"job_id": tid, "name": f"CAS:{tid}"}
        if ctrl is not None:
            meta["cancel_event"] = ctrl["cancel"]
        return meta
    return {}


_CAS_EXEC_POOL = BackgroundJobExecutorProxy(
    namespace="native_cas",
    max_workers=2,
    job_meta_resolver=_cas_proxy_meta_resolver,
)


def _resolve_configured_cas_workers(db=None) -> int:
    """读取用户配置的 cas_workers（限 1..8，默认 2），替代原硬编码并发上限。"""
    raw = 2
    try:
        if db is not None:
            cfg = load_dl302_config(get_or_create_dl302_setting(db))
            raw = int(cfg.get("cas_workers") or 2)
        else:
            from app.db.session import SessionLocal

            with SessionLocal() as sdb:
                cfg = load_dl302_config(get_or_create_dl302_setting(sdb))
                raw = int(cfg.get("cas_workers") or 2)
    except Exception as exc:
        logger.debug("resolve configured cas_workers fallback=2: %s", exc)
    return max(1, min(8, raw))


def _get_cas_exec_pool(max_workers: int | None = None) -> BackgroundJobExecutorProxy:
    global _CAS_EXEC_POOL
    eff_workers = max(1, min(8, int(max_workers))) if max_workers is not None else _resolve_configured_cas_workers()
    with _RUNTIME_LOCK:
        if _CAS_EXEC_POOL is None or getattr(_CAS_EXEC_POOL, "_shutdown", False):
            _CAS_EXEC_POOL = BackgroundJobExecutorProxy(
                namespace="native_cas",
                max_workers=eff_workers,
                job_meta_resolver=_cas_proxy_meta_resolver,
            )
        else:
            _CAS_EXEC_POOL._max_workers = eff_workers
        return _CAS_EXEC_POOL


def shutdown_native_cas_executor(*, wait: bool = False) -> None:
    """服务退出时取消运行/暂停中的 CAS 任务并关闭兼容代理（幂等，关后提交自动懒重建）。"""
    global _CAS_EXEC_POOL
    with _RUNTIME_LOCK:
        for ctrl in _TASK_CONTROLS.values():
            ctrl["cancel"].set()
            ctrl["pause"].clear()
        pool = _CAS_EXEC_POOL
        _CAS_EXEC_POOL = None  # type: ignore[assignment]
    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=True)


def is_native_cas_enabled() -> bool:
    raw = str(os.environ.get("CAS_BACKEND", "native") or "native").strip().lower()
    return raw != "dl302"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_store_db_path() -> Path:
    override = str(getattr(settings, "dl302_db_path", "") or "").strip()
    if override:
        p = Path(override)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    data_dir = Path(settings.resolved_app_data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "dl302.db"


def get_local_cas_store_dir(*, create: bool = False) -> Path:
    target = Path(settings.resolved_app_data_dir) / "cas_store"
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows if r["name"]}


def _connect_db() -> sqlite3.Connection:
    db_path = _resolve_store_db_path()
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS dl302_cas_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT UNIQUE NOT NULL,
            drive_type TEXT NOT NULL,
            account TEXT NOT NULL,
            base_path TEXT NOT NULL DEFAULT '',
            options_json TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            total_items INTEGER NOT NULL DEFAULT 0,
            done_items INTEGER NOT NULL DEFAULT 0,
            failed_items INTEGER NOT NULL DEFAULT 0,
            skipped_items INTEGER NOT NULL DEFAULT 0,
            total_bytes INTEGER NOT NULL DEFAULT 0,
            done_bytes INTEGER NOT NULL DEFAULT 0,
            current_item_id INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            finished_at DATETIME
        );
        CREATE TABLE IF NOT EXISTS dl302_cas_task_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            file_id TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            stage TEXT NOT NULL DEFAULT '',
            stage_done INTEGER NOT NULL DEFAULT 0,
            stage_total INTEGER NOT NULL DEFAULT 0,
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            error_class TEXT NOT NULL DEFAULT '',
            rapid_drive_types TEXT NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_cas_items_task_id ON dl302_cas_task_items(task_id);
        CREATE TABLE IF NOT EXISTS cas_hash_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            file_id TEXT DEFAULT '',
            file_path TEXT NOT NULL,
            size INTEGER NOT NULL,
            md5 TEXT NOT NULL,
            sha1 TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            pre_sha1 TEXT NOT NULL,
            pre_md5 TEXT NOT NULL,
            slice_md5 TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(account_id, file_path)
        );
        CREATE INDEX IF NOT EXISTS ix_cas_hash_cache_fid ON cas_hash_cache(account_id, file_id, size);
        CREATE INDEX IF NOT EXISTS ix_cas_hash_cache_path_size ON cas_hash_cache(file_path, size);
        CREATE INDEX IF NOT EXISTS ix_cas_hash_cache_size ON cas_hash_cache(size);
        """
    )
    if "rapid_detail_json" not in _table_columns(conn, "dl302_cas_task_items"):
        try:
            conn.execute("ALTER TABLE dl302_cas_task_items ADD COLUMN rapid_detail_json TEXT NOT NULL DEFAULT ''")
            conn.commit()
        except sqlite3.OperationalError as exc:
            logger.debug("ensure rapid_detail_json column skipped: %s", exc)
    return conn


def _truncate_hash(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= 16:
        return s
    return f"{s[:8]}...{s[-4:]}"


def _format_truncated_hashes(source: Any) -> dict[str, str] | None:
    if source is None:
        return None
    keys = ("md5", "sha1", "sha256", "pre_sha1", "pre_md5", "slice_md5")
    out: dict[str, str] = {}
    for k in keys:
        val = source.get(k) if isinstance(source, dict) else getattr(source, k, None)
        t = _truncate_hash(val)
        if t:
            out[k] = t
    return out or None


def _lookup_cached_hashes_dict(
    conn: sqlite3.Connection,
    *,
    file_path: str = "",
    file_id: str = "",
    size: int = 0,
) -> dict[str, str] | None:
    row = None
    if file_id and int(size or 0) > 0:
        row = conn.execute(
            """
            SELECT md5, sha1, sha256, pre_sha1, pre_md5, slice_md5
            FROM cas_hash_cache
            WHERE file_id = ? AND size = ?
            ORDER BY id DESC LIMIT 1
            """,
            (str(file_id), int(size)),
        ).fetchone()
    if row is None and file_path:
        row = conn.execute(
            """
            SELECT md5, sha1, sha256, pre_sha1, pre_md5, slice_md5
            FROM cas_hash_cache
            WHERE file_path = ?
            ORDER BY id DESC LIMIT 1
            """,
            (str(file_path),),
        ).fetchone()
    if row is None:
        return None
    return _format_truncated_hashes(dict(row))


def _dedupe_str_list(values: Any) -> list[str]:
    out: list[str] = []
    for v in values or []:
        s = str(v or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _parse_rapid_detail(raw_json: Any, fallback_hit_csv: Any) -> tuple[list[str], list[str], list[dict[str, object]]]:
    fallback_hits = _dedupe_str_list(str(fallback_hit_csv or "").split(","))
    raw = str(raw_json or "").strip()
    if not raw:
        return fallback_hits, [], []
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        logger.debug("parse rapid_detail_json failed: %s", exc)
        return fallback_hits, [], []
    if not isinstance(parsed, dict):
        return fallback_hits, [], []
    hit = _dedupe_str_list(parsed.get("hit_drives") if "hit_drives" in parsed else fallback_hits)
    probed = _dedupe_str_list(parsed.get("probed_drives") or [])
    results = parsed.get("results") if isinstance(parsed.get("results"), list) else []
    clean_results: list[dict[str, object]] = [r for r in results if isinstance(r, dict)]
    return hit, probed, clean_results


def _normalize_cas_status(raw: Any, *, is_item: bool = False) -> str:
    val = str(raw or "pending").strip().lower()
    if val in ("success", "partial", "completed", "finished"):
        return "done"
    if val == "canceled":
        return "cancelled"
    allowed = (
        {"pending", "running", "done", "failed", "skipped", "cancelled"}
        if is_item
        else {"pending", "running", "pausing", "paused", "done", "failed", "cancelled"}
    )
    return val if val in allowed else "failed"


def _row_to_task_dict(
    row: sqlite3.Row,
    *,
    conn: sqlite3.Connection | None = None,
    include_detail: bool = False,
) -> dict[str, object]:
    d = dict(row)
    task_id = str(d.get("task_id") or "")
    rapid_hit_drives: list[str] = []
    rapid_probed_drives: list[str] = []
    hashes_preview: dict[str, str] | None = None

    if include_detail and conn is not None and task_id:
        item_rows = conn.execute(
            "SELECT * FROM dl302_cas_task_items WHERE task_id = ? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        for ir in item_rows:
            idict = dict(ir)
            hit, probed, _res = _parse_rapid_detail(idict.get("rapid_detail_json"), idict.get("rapid_drive_types"))
            for h_drv in hit:
                if h_drv not in rapid_hit_drives:
                    rapid_hit_drives.append(h_drv)
            for p_drv in probed:
                if p_drv not in rapid_probed_drives:
                    rapid_probed_drives.append(p_drv)
            if hashes_preview is None:
                hashes_preview = _lookup_cached_hashes_dict(
                    conn,
                    file_path=str(idict.get("file_path") or ""),
                    file_id=str(idict.get("file_id") or ""),
                    size=int(idict.get("size") or 0),
                )

    return {
        "id": int(d.get("id") or 0),
        "task_id": task_id,
        "drive_type": str(d.get("drive_type") or ""),
        "account": str(d.get("account") or ""),
        "base_path": str(d.get("base_path") or ""),
        "status": _normalize_cas_status(d.get("status"), is_item=False),
        "total_items": int(d.get("total_items") or 0),
        "done_items": int(d.get("done_items") or 0),
        "failed_items": int(d.get("failed_items") or 0),
        "skipped_items": int(d.get("skipped_items") or 0),
        "total_bytes": int(d.get("total_bytes") or 0),
        "done_bytes": int(d.get("done_bytes") or 0),
        "current_item_id": int(d.get("current_item_id") or 0),
        "last_error": str(d.get("last_error") or ""),
        "created_at": str(d.get("created_at") or "") or None,
        "updated_at": str(d.get("updated_at") or "") or None,
        "finished_at": str(d.get("finished_at") or "") or None,
        "hashes": hashes_preview,
        "rapid_hit_drives": rapid_hit_drives,
        "rapid_probed_drives": rapid_probed_drives,
    }


def _row_to_item_dict(row: sqlite3.Row, *, conn: sqlite3.Connection | None = None) -> dict[str, object]:
    d = dict(row)
    file_id = str(d.get("file_id") or "")
    file_path = str(d.get("file_path") or "")
    size = int(d.get("size") or 0)
    rapid_hit, rapid_probed, rapid_results = _parse_rapid_detail(
        d.get("rapid_detail_json"),
        d.get("rapid_drive_types"),
    )
    hashes_preview = (
        _lookup_cached_hashes_dict(conn, file_path=file_path, file_id=file_id, size=size)
        if conn is not None
        else None
    )
    return {
        "id": int(d.get("id") or 0),
        "task_id": str(d.get("task_id") or ""),
        "file_id": file_id,
        "file_path": file_path,
        "name": str(d.get("name") or ""),
        "size": size,
        "status": _normalize_cas_status(d.get("status"), is_item=True),
        "stage": str(d.get("stage") or ""),
        "stage_done": int(d.get("stage_done") or 0),
        "stage_total": int(d.get("stage_total") or 0),
        "retry_count": int(d.get("retry_count") or 0),
        "last_error": str(d.get("last_error") or ""),
        "error_class": str(d.get("error_class") or ""),
        "rapid_drive_types": ",".join(rapid_hit),
        "hashes": hashes_preview,
        "rapid_hit_drives": rapid_hit,
        "rapid_probed_drives": rapid_probed,
        "rapid_results": rapid_results,
        "created_at": str(d.get("created_at") or "") or None,
        "updated_at": str(d.get("updated_at") or "") or None,
    }


def compute_stream_hashes(
    chunks: Any,
    *,
    expected_size: int = 0,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> cas_rapid_upload.FileHashes:
    """单遍流式同步计算全量多网盘秒传指纹：MD5 / SHA1 / SHA256 / 115 pre_sha1 / 189 slice_md5。"""
    md5_h = hashlib.md5()
    sha1_h = hashlib.sha1()
    sha256_h = hashlib.sha256()
    pre_sha1_h = hashlib.sha1()
    pre_md5_h = hashlib.md5()
    pre_remaining = _PRE_HASH_BYTES

    slice_md5s: list[str] = []
    cur_slice_h = hashlib.md5()
    cur_slice_len = 0
    total_bytes = 0
    last_cb_ts = 0.0

    for piece in chunks:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("CAS 任务已取消")
        while pause_event is not None and pause_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("CAS 任务已取消")
            time.sleep(0.2)
        if not piece:
            continue
        mv = memoryview(piece)
        plen = len(mv)
        total_bytes += plen
        md5_h.update(mv)
        sha1_h.update(mv)
        sha256_h.update(mv)

        if pre_remaining > 0:
            take = min(pre_remaining, plen)
            pre_sha1_h.update(mv[:take])
            pre_md5_h.update(mv[:take])
            pre_remaining -= take

        offset = 0
        while offset < plen:
            space = _CLOUD189_SLICE_BYTES - cur_slice_len
            take = min(space, plen - offset)
            cur_slice_h.update(mv[offset:offset + take])
            cur_slice_len += take
            offset += take
            if cur_slice_len >= _CLOUD189_SLICE_BYTES:
                slice_md5s.append(cur_slice_h.hexdigest().upper())
                cur_slice_h = hashlib.md5()
                cur_slice_len = 0

        if progress_cb is not None:
            now = time.monotonic()
            if now - last_cb_ts >= 0.4 or (expected_size > 0 and total_bytes >= expected_size):
                last_cb_ts = now
                progress_cb(total_bytes, expected_size or total_bytes)

    if cur_slice_len > 0:
        slice_md5s.append(cur_slice_h.hexdigest().upper())

    file_md5 = md5_h.hexdigest().lower()
    if len(slice_md5s) > 1:
        slice_md5 = hashlib.md5("\n".join(slice_md5s).encode("utf-8")).hexdigest().lower()
    else:
        slice_md5 = file_md5

    return cas_rapid_upload.FileHashes(
        size=total_bytes,
        md5=file_md5,
        sha1=sha1_h.hexdigest().lower(),
        sha256=sha256_h.hexdigest().lower(),
        pre_sha1=pre_sha1_h.hexdigest().lower(),
        pre_md5=pre_md5_h.hexdigest().lower(),
        slice_md5=slice_md5,
    )


def _row_to_file_hashes(row: sqlite3.Row) -> cas_rapid_upload.FileHashes:
    return cas_rapid_upload.FileHashes(
        size=int(row["size"]),
        md5=str(row["md5"]),
        sha1=str(row["sha1"]),
        sha256=str(row["sha256"]),
        pre_sha1=str(row["pre_sha1"]),
        pre_md5=str(row["pre_md5"]),
        slice_md5=str(row["slice_md5"]),
    )


_HEX_RE = re.compile(r"^[0-9a-f]+$")


def _build_hashes_from_native_content_hash(
    drive_type: str,
    content_hash: str,
    size: int,
) -> cas_rapid_upload.FileHashes | None:
    """复用 lsdir 缓存里网盘原生返回的 content_hash（如 115/阿里 SHA1、123/夸克/天翼 MD5、移动 SHA256），免整片下载。"""
    h = str(content_hash or "").strip().lower()
    if not h or not _HEX_RE.match(h):
        return None
    dt = str(drive_type or "").strip().lower()
    sz = max(0, int(size or 0))
    md5_val = ""
    sha1_val = ""
    sha256_val = ""
    slice_md5_val = ""
    if len(h) == 32 and dt in {"123pan", "quark", "uc", "cloud189", "baidu", "guangya"}:
        md5_val = h
        if 0 < sz <= _CLOUD189_SLICE_BYTES:
            slice_md5_val = h
    elif len(h) == 40 and dt in {"115", "aliyun", "quark", "uc"}:
        sha1_val = h
    elif len(h) == 64 and dt in {"cloud139"}:
        sha256_val = h
    else:
        return None
    return cas_rapid_upload.FileHashes(
        size=sz,
        md5=md5_val,
        sha1=sha1_val,
        sha256=sha256_val,
        pre_sha1="",
        pre_md5="",
        slice_md5=slice_md5_val,
    )


def _fetch_pre_hashes_128k(url: str, headers: dict[str, str] | None) -> tuple[str, str]:
    """仅拉取源文件前 128 KiB（Range: bytes=0-131071）算出 pre_sha1 与 pre_md5，用于 115 等秒传免整片下载。"""
    if not url:
        return "", ""
    req_headers = dict(headers or {})
    req_headers["Range"] = f"bytes=0-{_PRE_HASH_BYTES - 1}"
    try:
        with requests.get(url, headers=req_headers, timeout=(10, 20), stream=True, allow_redirects=True) as resp:
            if resp.status_code not in (200, 206):
                return "", ""
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                need = _PRE_HASH_BYTES - len(buf)
                if need <= 0:
                    break
                buf.extend(chunk[:need])
                if len(buf) >= _PRE_HASH_BYTES:
                    break
            if not buf:
                return "", ""
            raw = bytes(buf)
            return hashlib.sha1(raw).hexdigest().lower(), hashlib.md5(raw).hexdigest().lower()
    except Exception as exc:
        logger.debug("fetch 128k pre-hash skipped: %s", exc)
        return "", ""


def _hashes_cover_drive(hashes: cas_rapid_upload.FileHashes | None, target_drive_type: str) -> bool:
    if hashes is None:
        return False
    req = cas_rapid_upload._DRIVE_REQUIRED_HASHES.get(str(target_drive_type or "").strip(), ())
    if not req:
        return False
    return all(bool(getattr(hashes, field, "")) for field in req)


def _write_back_rapid_replica_to_lsdir_cache(
    *,
    account_id: int,
    drive_type: str,
    remote_path: str,
    file_id: str,
    file_name: str,
    file_size: int,
    hashes: cas_rapid_upload.FileHashes,
) -> None:
    """跨盘秒传成功后即时把新副本写入目标账号 lsdir_cache，文件管理与 /dl2/ 立即可见。"""
    if not account_id or not remote_path or not file_id:
        return
    try:
        from app.db.session import SessionLocal
        from app.services.drive_account_lsdir_cache import upsert_drive_account_lsdir_items

        norm_path = "/" + str(remote_path).strip().strip("/")
        parent_path = str(PurePosixPath(norm_path).parent)
        if not parent_path.startswith("/"):
            parent_path = "/" + parent_path.lstrip("/")
        c_hash = ""
        dt = str(drive_type or "").strip().lower()
        if dt in {"115", "aliyun"} and hashes.sha1:
            c_hash = hashes.sha1
        elif dt == "cloud139" and hashes.sha256:
            c_hash = hashes.sha256
        elif hashes.md5:
            c_hash = hashes.md5
        with SessionLocal() as wdb:
            upsert_drive_account_lsdir_items(
                wdb,
                account_id=int(account_id),
                drive_type=str(drive_type or ""),
                parent_path=parent_path,
                parent_fid="",
                items=[
                    {
                        "fid": str(file_id),
                        "name": str(file_name or PurePosixPath(norm_path).name),
                        "full_path": norm_path,
                        "is_dir": False,
                        "size": int(file_size or hashes.size or 0),
                        "content_hash": c_hash or None,
                    }
                ],
                prune_missing=False,
            )
            wdb.commit()
    except Exception as wb_exc:
        logger.debug("cas rapid replica lsdir write-back skipped acc=%s path=%s err=%s", account_id, remote_path, wb_exc)


def _lookup_native_content_hash(account_id: int, file_path: str, file_id: str) -> str:
    """从 DriveAccountLsdirCache 查询源文件网盘自带 content_hash。"""
    try:
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            row = None
            if file_path:
                row = db.execute(
                    select(DriveAccountLsdirCache.content_hash).where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        DriveAccountLsdirCache.full_path == str(file_path),
                    )
                ).scalars().first()
            if not row and file_id:
                row = db.execute(
                    select(DriveAccountLsdirCache.content_hash).where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        DriveAccountLsdirCache.fid == str(file_id),
                    )
                ).scalars().first()
            return str(row or "").strip()
    except Exception as exc:
        logger.debug("lookup native content_hash skipped acc=%s path=%s err=%s", account_id, file_path, exc)
        return ""


def _verify_pre_md5_sample(
    url: str,
    headers: dict[str, str] | None,
    expected_pre_md5: str,
) -> bool | None:
    """D-28: 读取源直链前 128 KiB 计算 pre_md5，用于低成本核验跨账号缓存候选是否为同一内容。

    返回 True（抽样一致）、False（明确不一致）、None（上游拒绝/不可抽样）。
    """
    want = str(expected_pre_md5 or "").strip().lower()
    if not url or not want:
        return None
    req_headers = dict(headers or {})
    req_headers["Range"] = f"bytes=0-{_PRE_HASH_BYTES - 1}"
    try:
        resp = requests.get(url, headers=req_headers, timeout=(10, 20), stream=True, allow_redirects=True)
        try:
            if resp.status_code not in (200, 206):
                return None
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                need = _PRE_HASH_BYTES - len(buf)
                if need <= 0:
                    break
                buf.extend(chunk[:need])
                if len(buf) >= _PRE_HASH_BYTES:
                    break
            if not buf:
                return None
            actual = hashlib.md5(bytes(buf)).hexdigest().lower()
            return actual == want
        finally:
            resp.close()
    except Exception as exc:
        logger.debug("verify pre_md5 sample skipped: %s", exc)
        return None


def lookup_cached_hashes_with_source(
    account_id: int,
    file_path: str,
    file_id: str,
    size: int,
    *,
    allow_cross_account: bool = True,
    strict_cross_account: bool = True,
    expected_md5: str = "",
    expected_pre_md5: str = "",
) -> tuple[cas_rapid_upload.FileHashes | None, str]:
    """查找内容哈希缓存（D-28 加固版，严禁仅靠同体积/末级文件名跨账号张冠李戴）。

    - 本账号命中（`account_id` + `file_path` + `size` 或 `file_id` + `size`）：若传入 `expected_md5`/`expected_pre_md5`
      则必须一致，命中返回 `(hashes, "cache")`；
    - 跨账号命中：彻底移除「仅凭末级文件名 + 同体积」的宽松匹配；仅匹配完全相同的 `(file_path, size)`，
      且当同一 `(file_path, size)` 在缓存中存在多个不同 MD5 冲突时直接拒绝复用；
      - `strict_cross_account=True`（默认，用于真实写 `.cas` 与秒传）：必须提供且匹配 `expected_md5` 或 `expected_pre_md5`
        才允许跨账号复用（返回 `"cross_account_verified"`），否则返回 `(None, "missing")`；
      - `strict_cross_account=False`（仅限只读试算）：无冲突时返回 `(hashes, "cross_account_cache")` 并由调用方标 `confidence="low"`。
    """
    clean_fp = str(file_path or "").strip()
    expected_size = int(size or 0)
    want_md5 = str(expected_md5 or "").strip().lower()
    want_pre = str(expected_pre_md5 or "").strip().lower()

    def _matches_expected(h: cas_rapid_upload.FileHashes) -> bool:
        if want_md5 and h.md5 and h.md5.lower() != want_md5:
            return False
        if want_pre and h.pre_md5 and h.pre_md5.lower() != want_pre:
            return False
        return True

    conn = _connect_db()
    try:
        if expected_size > 0:
            row = conn.execute(
                "SELECT size, md5, sha1, sha256, pre_sha1, pre_md5, slice_md5 FROM cas_hash_cache "
                "WHERE account_id = ? AND file_path = ? AND size = ?",
                (int(account_id), clean_fp, expected_size),
            ).fetchone()
            if row is not None:
                h = _row_to_file_hashes(row)
                if _matches_expected(h):
                    return h, "cache"
                return None, "missing"
            if file_id:
                row = conn.execute(
                    "SELECT size, md5, sha1, sha256, pre_sha1, pre_md5, slice_md5 FROM cas_hash_cache "
                    "WHERE account_id = ? AND file_id = ? AND size = ? LIMIT 1",
                    (int(account_id), str(file_id), expected_size),
                ).fetchone()
                if row is not None:
                    h = _row_to_file_hashes(row)
                    if _matches_expected(h):
                        return h, "cache"
                    return None, "missing"
            if allow_cross_account and clean_fp:
                rows = conn.execute(
                    "SELECT size, md5, sha1, sha256, pre_sha1, pre_md5, slice_md5 FROM cas_hash_cache "
                    "WHERE file_path = ? AND size = ? ORDER BY id DESC LIMIT 10",
                    (clean_fp, expected_size),
                ).fetchall()
                if rows:
                    distinct_md5s = {str(r["md5"] or "").strip().lower() for r in rows if str(r["md5"] or "").strip()}
                    # 若同一 (file_path, size) 存在多个不同 MD5（换源/重压版本冲突），严禁盲目跨账号复用
                    if len(distinct_md5s) > 1 and not (want_md5 or want_pre):
                        return None, "missing"
                    for r in rows:
                        h = _row_to_file_hashes(r)
                        if want_md5 or want_pre:
                            if _matches_expected(h) and ((want_md5 and h.md5.lower() == want_md5) or (want_pre and h.pre_md5.lower() == want_pre)):
                                return h, "cross_account_verified"
                        elif not strict_cross_account:
                            return h, "cross_account_cache"
            return None, "missing"

        # expected_size <= 0（目标账号尚未扫描 lsdir）：本账号精确路径命中；跨账号仅在严格条件满足或显式非严格只读试算时返回
        if clean_fp:
            row = conn.execute(
                "SELECT size, md5, sha1, sha256, pre_sha1, pre_md5, slice_md5 FROM cas_hash_cache "
                "WHERE account_id = ? AND file_path = ? ORDER BY id DESC LIMIT 1",
                (int(account_id), clean_fp),
            ).fetchone()
            if row is not None:
                h = _row_to_file_hashes(row)
                if _matches_expected(h):
                    return h, "cache"
                return None, "missing"
            if allow_cross_account:
                rows = conn.execute(
                    "SELECT size, md5, sha1, sha256, pre_sha1, pre_md5, slice_md5 FROM cas_hash_cache "
                    "WHERE file_path = ? ORDER BY id DESC LIMIT 10",
                    (clean_fp,),
                ).fetchall()
                if rows:
                    distinct_md5s = {str(r["md5"] or "").strip().lower() for r in rows if str(r["md5"] or "").strip()}
                    if len(distinct_md5s) > 1 and not (want_md5 or want_pre):
                        return None, "missing"
                    for r in rows:
                        h = _row_to_file_hashes(r)
                        if want_md5 or want_pre:
                            if _matches_expected(h) and ((want_md5 and h.md5.lower() == want_md5) or (want_pre and h.pre_md5.lower() == want_pre)):
                                return h, "cross_account_verified"
                        elif not strict_cross_account:
                            return h, "cross_account_cache"
        return None, "missing"
    finally:
        conn.close()


def lookup_cached_hashes(
    account_id: int,
    file_path: str,
    file_id: str,
    size: int,
    *,
    expected_md5: str = "",
    expected_pre_md5: str = "",
) -> cas_rapid_upload.FileHashes | None:
    """严格哈希缓存查询（用于写 `.cas` 侧车与真实秒传）：跨账号命中必须通过已知 md5/pre_md5 核验，绝不凭体积猜测。"""
    if int(size or 0) <= 0:
        return None
    hashes, _src = lookup_cached_hashes_with_source(
        account_id,
        file_path,
        file_id,
        size,
        allow_cross_account=bool(expected_md5 or expected_pre_md5),
        strict_cross_account=True,
        expected_md5=expected_md5,
        expected_pre_md5=expected_pre_md5,
    )
    return hashes


def save_cached_hashes(account_id: int, file_path: str, file_id: str, hashes: cas_rapid_upload.FileHashes) -> None:
    conn = _connect_db()
    try:
        conn.execute(
            """
            INSERT INTO cas_hash_cache
                (account_id, file_id, file_path, size, md5, sha1, sha256, pre_sha1, pre_md5, slice_md5, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, file_path) DO UPDATE SET
                file_id = excluded.file_id,
                size = excluded.size,
                md5 = excluded.md5,
                sha1 = excluded.sha1,
                sha256 = excluded.sha256,
                pre_sha1 = excluded.pre_sha1,
                pre_md5 = excluded.pre_md5,
                slice_md5 = excluded.slice_md5,
                updated_at = excluded.updated_at
            """,
            (
                int(account_id),
                str(file_id or ""),
                str(file_path),
                int(hashes.size),
                hashes.md5,
                hashes.sha1,
                hashes.sha256,
                hashes.pre_sha1,
                hashes.pre_md5,
                hashes.slice_md5,
                _now_iso(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _rel_media_path(file_path: str, base_paths: list[str]) -> str:
    norm = "/" + str(file_path or "").strip().strip("/")
    for bp in sorted(base_paths, key=len, reverse=True):
        nb = "/" + str(bp or "").strip().strip("/")
        if nb == "/":
            return norm.lstrip("/")
        if norm.startswith(nb + "/"):
            return norm[len(nb) + 1:].lstrip("/")
    return norm.lstrip("/")


rel_media_path = _rel_media_path


def build_cas_manifest(
    *,
    name: str,
    rel_path: str,
    hashes: cas_rapid_upload.FileHashes,
    sources: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema_version": CAS_SCHEMA_VERSION,
        "engine": "cloudautostrm-native-cas",
        "name": name,
        "rel_path": rel_path,
        "size": hashes.size,
        "hashes": {
            "md5": hashes.md5,
            "sha1": hashes.sha1,
            "sha256": hashes.sha256,
            "pre_sha1": hashes.pre_sha1,
            "pre_md5": hashes.pre_md5,
            "slice_md5": hashes.slice_md5,
        },
        "sources": sources,
        "updated_at": _now_iso(),
    }


_LEGACY_CAS_LOCKS_GUARD = threading.Lock()
_LEGACY_CAS_LOCKS: dict[str, threading.Lock] = {}
_HELD_LEGACY_CAS_LOCKS = threading.local()

_REMATERIALIZE_COOLDOWN_LOCK = threading.Lock()
_REMATERIALIZE_FAIL_COOLDOWN: OrderedDict[str, tuple[float | None, str]] = OrderedDict()
_REMATERIALIZE_FAIL_COOLDOWN_SEC = 60.0
_REMATERIALIZE_COOLDOWN_MAX = 2048


def _get_legacy_cas_lock(norm_key: str) -> threading.Lock:
    key = str(norm_key or "").strip().lower()
    with _LEGACY_CAS_LOCKS_GUARD:
        lock = _LEGACY_CAS_LOCKS.get(key)
        if lock is None:
            if len(_LEGACY_CAS_LOCKS) > 2048:
                # 仅清理未持锁条目，避免长驻内存增长
                for k in [kk for kk, lk in list(_LEGACY_CAS_LOCKS.items()) if not lk.locked()][:1024]:
                    _LEGACY_CAS_LOCKS.pop(k, None)
            lock = threading.Lock()
            _LEGACY_CAS_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _acquire_legacy_cas_lock(norm_key: str) -> Iterator[None]:
    """基于 _get_legacy_cas_lock 的同线程可重入 single-flight 上下文（防回退重拉云端 .cas 时自锁）。"""
    key = str(norm_key or "").strip().lower()
    held: set[str] | None = getattr(_HELD_LEGACY_CAS_LOCKS, "keys", None)
    if held is None:
        held = set()
        _HELD_LEGACY_CAS_LOCKS.keys = held
    if key in held:
        yield
        return
    lock = _get_legacy_cas_lock(key)
    lock.acquire()
    held.add(key)
    try:
        yield
    finally:
        held.discard(key)
        lock.release()


def clear_rematerialize_cooldown() -> None:
    """清空 CAS 秒传自愈失败冷却表（供测试与手工清缓存联动）。"""
    with _REMATERIALIZE_COOLDOWN_LOCK:
        _REMATERIALIZE_FAIL_COOLDOWN.clear()


def _rematerialize_cooldown_key(
    lock_key: str,
    allowed_drive_keys: set[str] | None,
    excluded_set: set[int],
) -> str:
    norm_key = str(lock_key or "").strip().lower()
    allow_sig = "*" if allowed_drive_keys is None else ",".join(sorted(str(x).strip().lower() for x in allowed_drive_keys if str(x).strip()))
    excl_sig = ",".join(str(x) for x in sorted(excluded_set)) if excluded_set else ""
    return f"{norm_key}|a={allow_sig}|e={excl_sig}"


def _check_rematerialize_cooldown(cd_key: str) -> tuple[bool, float, str]:
    now = time.monotonic()
    with _REMATERIALIZE_COOLDOWN_LOCK:
        entry = _REMATERIALIZE_FAIL_COOLDOWN.get(cd_key)
        if entry is None:
            return False, 0.0, ""
        expires_at, reason = entry
        if expires_at is None or now >= expires_at:
            _REMATERIALIZE_FAIL_COOLDOWN.pop(cd_key, None)
            return False, 0.0, ""
        _REMATERIALIZE_FAIL_COOLDOWN.move_to_end(cd_key)
        return True, max(0.0, expires_at - now), reason


def _record_rematerialize_cooldown(
    cd_key: str,
    reason: str,
    *,
    ttl_sec: float = _REMATERIALIZE_FAIL_COOLDOWN_SEC,
) -> None:
    expires_at: float | None = time.monotonic() + max(1.0, float(ttl_sec))
    with _REMATERIALIZE_COOLDOWN_LOCK:
        _REMATERIALIZE_FAIL_COOLDOWN[cd_key] = (expires_at, str(reason or "")[:300])
        _REMATERIALIZE_FAIL_COOLDOWN.move_to_end(cd_key)
        while len(_REMATERIALIZE_FAIL_COOLDOWN) > _REMATERIALIZE_COOLDOWN_MAX:
            _REMATERIALIZE_FAIL_COOLDOWN.popitem(last=False)


def _clear_rematerialize_cooldown_entry(cd_key: str) -> None:
    with _REMATERIALIZE_COOLDOWN_LOCK:
        _REMATERIALIZE_FAIL_COOLDOWN.pop(cd_key, None)


def _atomic_write_json_file(target: Path, payload: dict[str, Any]) -> None:
    """同目录临时文件 + os.replace 原子写入 JSON，避免并发写坏 .cas 清单。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".castmp.{uuid.uuid4().hex[:12]}"
    tmp_path = target.parent / tmp_name
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError as cleanup_exc:
            logger.debug("cleanup cas temp file failed path=%s err=%s", tmp_path, cleanup_exc)
        raise


def _strip_cas_root_prefix(rel_path: str, cas_root_dir: str = "") -> str:
    """按大小写不敏感剥离 rel_path 头部已有的 cas_root_dir / cas / CAS 前缀，避免落盘双前缀（cas/cas/）。"""
    parts = [p for p in str(rel_path or "").strip().strip("/").split("/") if p and p not in (".", "..")]
    if not parts:
        return ""
    root_segs = [p.lower() for p in str(cas_root_dir or "").strip().strip("/").split("/") if p and p not in (".", "..")]
    while parts:
        lower_parts = [p.lower() for p in parts]
        if root_segs and len(parts) > len(root_segs) and lower_parts[: len(root_segs)] == root_segs:
            parts = parts[len(root_segs) :]
            continue
        if len(parts) > 1 and lower_parts[0] == "cas":
            parts = parts[1:]
            continue
        break
    return "/".join(parts)


def _safe_local_cas_path(cas_root_dir: str, rel_path: str) -> Path:
    root = get_local_cas_store_dir(create=True)
    clean_root = str(cas_root_dir or "cas").strip().strip("/") or "cas"
    clean_rel = _strip_cas_root_prefix(rel_path, clean_root)
    parts = [p for p in (clean_root.split("/") + clean_rel.split("/")) if p and p not in (".", "..")]
    if not parts:
        parts = ["unnamed"]
    parts[-1] = parts[-1] if parts[-1].lower().endswith(".cas") else f"{parts[-1]}.cas"
    target = root.joinpath(*parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _locate_local_cas_manifest_file(
    clean_path: str,
    *,
    cas_root_dir: str = "",
) -> tuple[Path | None, dict[str, Any] | None]:
    """定位本地 `.cas` 清单的精确磁盘路径与解析内容，供读取与自愈原地覆写共用单一真相源。"""
    store = get_local_cas_store_dir(create=False)
    if not store.exists():
        return None, None
    norm = str(clean_path or "").strip().strip("/")
    if not norm:
        return None, None
    if not norm.lower().endswith(".cas"):
        norm = f"{norm}.cas"
    candidates: list[Path] = []
    safe_parts = [p for p in norm.split("/") if p and p not in (".", "..")]
    if safe_parts:
        candidates.append(store.joinpath(*safe_parts))
    clean_root = str(cas_root_dir or "").strip().strip("/")
    if clean_root and safe_parts and not norm.startswith(clean_root + "/"):
        root_parts = [p for p in clean_root.split("/") if p and p not in (".", "..")]
        candidates.append(store.joinpath(*(root_parts + safe_parts)))
    for default_root in ("cas", "CAS"):
        if safe_parts and safe_parts[0] != default_root and clean_root != default_root:
            candidates.append(store.joinpath(default_root, *safe_parts))
    # D-17 容错：若调用方带入了媒体库根前缀（如 `/dl2/cas/媒体库/电视剧/...`），自动剥离首段再匹配
    if len(safe_parts) >= 2:
        stripped = safe_parts[1:]
        candidates.append(store.joinpath(*stripped))
        if clean_root:
            root_parts = [p for p in clean_root.split("/") if p and p not in (".", "..")]
            candidates.append(store.joinpath(*(root_parts + stripped)))
        for default_root in ("cas", "CAS"):
            if clean_root != default_root:
                candidates.append(store.joinpath(default_root, *stripped))
    store_root = store.resolve()
    for cand in candidates:
        try:
            resolved = cand.resolve()
            if not resolved.is_relative_to(store_root):
                continue
            if resolved.is_file():
                data = json.loads(resolved.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("sources"), list):
                    return resolved, data
        except Exception as exc:
            logger.debug("read local cas manifest failed path=%s err=%s", cand, exc)
    return None, None


def read_local_cas_manifest(clean_path: str, *, cas_root_dir: str = "") -> dict[str, Any] | None:
    """供 `/dl2/` 播放通路读取本地 `.cas` 多源聚合清单（毫秒级，零网络延迟）。

    兼容传入带 `.cas` 或不带 `.cas` 后缀的路径，以及是否携带 `cas_root_dir` 前缀（如 `cas/` / `CAS/`）。
    """
    _path, data = _locate_local_cas_manifest_file(clean_path, cas_root_dir=cas_root_dir)
    return data


def _collect_target_files(
    db,
    *,
    account_id: int,
    base_paths: list[str],
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
) -> list[dict[str, Any]]:
    rows = db.execute(
        select(DriveAccountLsdirCache)
        .where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
        )
        .order_by(DriveAccountLsdirCache.full_path.asc())
    ).scalars().all()

    norm_bases = ["/" + str(b or "").strip().strip("/") for b in base_paths if str(b or "").strip()]
    norm_dirs = ["/" + str(d or "").strip().strip("/") for d in (dir_paths or []) if str(d or "").strip()]
    norm_files = {"/" + str(f or "").strip().strip("/") for f in (file_paths or []) if str(f or "").strip()}
    is_delta = bool(norm_dirs or norm_files)

    out: list[dict[str, Any]] = []
    for row in rows:
        fp = "/" + str(row.full_path or "").strip().strip("/")
        suffix = PurePosixPath(fp).suffix.lower()
        if suffix not in _VIDEO_EXTS:
            continue
        if norm_bases and not any(b == "/" or fp == b or fp.startswith(b + "/") for b in norm_bases):
            continue
        if is_delta:
            matched_file = fp in norm_files
            matched_dir = any(fp == d or fp.startswith(d + "/") for d in norm_dirs)
            if not (matched_file or matched_dir):
                continue
        out.append({
            "file_id": str(row.fid or ""),
            "file_path": fp,
            "name": str(row.name or PurePosixPath(fp).name),
            "size": int(row.size or 0),
        })
    return out


collect_target_files = _collect_target_files


def _update_task_row(conn: sqlite3.Connection, task_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = _now_iso()
    sets = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [task_id]
    conn.execute(f"UPDATE dl302_cas_tasks SET {sets} WHERE task_id = ?", vals)
    conn.commit()


def _update_item_row(conn: sqlite3.Connection, item_id: int, **fields: Any) -> None:
    if not fields:
        return
    if "updated_at" in _table_columns(conn, "dl302_cas_task_items"):
        fields.setdefault("updated_at", _now_iso())
    sets = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [int(item_id)]
    conn.execute(f"UPDATE dl302_cas_task_items SET {sets} WHERE id = ?", vals)
    conn.commit()


def _execute_cas_task_worker(
    task_id: str,
    *,
    account_id: int,
    drive_type: str,
    account_name: str,
    base_paths: list[str],
    cas_root_dir: str,
    fast_compute: bool,
    fast_compute_only: bool = False,
    target_account_ids: list[int] | None = None,
) -> None:
    from app.db.session import SessionLocal
    from app.services.drive_accounts import resolve_drive_account_config
    from app.services.dl302_cas import refresh_dl302_cas_output_directory_cache

    with _RUNTIME_LOCK:
        ctrl = _TASK_CONTROLS.setdefault(
            task_id,
            {"pause": threading.Event(), "cancel": threading.Event()},
        )
    pause_ev = ctrl["pause"]
    cancel_ev = ctrl["cancel"]

    conn = _connect_db()
    done_items = 0
    failed_items = 0
    skipped_items = 0
    done_bytes = 0
    last_error = ""
    touched_rel_dirs: set[str] = set()
    remote_cas_uploaded = False

    try:
        _update_task_row(conn, task_id, status="running")
        items = conn.execute(
            "SELECT * FROM dl302_cas_task_items WHERE task_id = ? ORDER BY id ASC",
            (task_id,),
        ).fetchall()

        # 预查同库所有已启用的其它目标网盘账号，用于跨盘秒传试探；同时读取源账号根同步目录，
        # 确保用户传入子目录级 base_path（如单作品目录）时 rel_path 仍相对媒体根目录对齐 /dl2/ 与 cas_store/
        other_targets: list[tuple[int, str, str, dict[str, Any]]] = []
        src_account_cfg: dict[str, Any] = {}
        media_roots: list[str] = []
        with SessionLocal() as db:
            all_accounts = db.execute(
                select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
            ).scalars().all()
            for acc in all_accounts:
                cfg = resolve_drive_account_config(acc)
                if int(acc.id) == int(account_id):
                    src_account_cfg = cfg
                    try:
                        media_roots = extract_dl302_cas_base_paths(acc)
                    except Exception as root_exc:
                        logger.debug("native cas resolve media_roots fallback to base_paths: %s", root_exc)
                    continue
                if str(acc.drive_type) in cas_rapid_upload.RAPID_UPLOAD_DRIVES:
                    if target_account_ids and int(acc.id) not in target_account_ids:
                        continue
                    other_targets.append((int(acc.id), str(acc.drive_type), str(acc.name), cfg))

        effective_rel_roots = media_roots or base_paths
        drive_key = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(drive_type, drive_type)
        # 按需初始化目标适配器（惰性缓存，单个任务内复用）
        target_adapters: dict[int, Any] = {}
        src_adapter: Any | None = None

        for row in items:
            if cancel_ev.is_set():
                break
            while pause_ev.is_set():
                if cancel_ev.is_set():
                    break
                time.sleep(0.2)
            if cancel_ev.is_set():
                break

            item_id = int(row["id"])
            file_id = str(row["file_id"] or "")
            file_path = str(row["file_path"] or "")
            file_name = str(row["name"] or PurePosixPath(file_path).name)
            file_size = int(row["size"] or 0)
            rel_path = _rel_media_path(file_path, effective_rel_roots)
            rel_dir = str(PurePosixPath(rel_path).parent).strip(".")
            if rel_dir:
                touched_rel_dirs.add(rel_dir)

            _update_task_row(conn, task_id, current_item_id=item_id)
            _update_item_row(conn, item_id, status="running", stage="hash", stage_done=0, stage_total=file_size)

            try:
                hashes = lookup_cached_hashes(account_id, file_path, file_id, file_size) if fast_compute else None
                hash_origin = "cache" if hashes is not None else "missing"
                source_url = ""
                source_headers: dict[str, str] = {}

                # 通过自研 /dl2/ 解析直链（P2-2 M-23：透传精确 account_id，杜绝多账号串号污染哈希缓存）
                def _resolve_link_for_item() -> dl2_redirect.DirectLink:
                    with SessionLocal() as db:
                        try:
                            return dl2_redirect.resolve_direct_link(
                                db, drive_key, rel_path, account_id=account_id, already_decoded=True
                            )
                        except dl2_redirect.Dl2PathNotFoundError:
                            alt = file_path.lstrip("/")
                            if alt and alt != rel_path:
                                return dl2_redirect.resolve_direct_link(
                                    db, drive_key, alt, account_id=account_id, already_decoded=True
                                )
                            raise

                def _lazy_resolve_source_url() -> tuple[str, dict[str, str]]:
                    nonlocal source_url, source_headers
                    if not source_url:
                        lnk = _resolve_link_for_item()
                        source_url = lnk.url
                        source_headers = dict(lnk.upstream_headers)
                    return source_url, dict(source_headers)

                # Batch 4 P0: 缓存未命中时优先复用 lsdir_cache 里网盘原生自带的 content_hash（如 115/阿里 sha1、123/夸克 md5、139 sha256）
                target_dtypes = [t_dtype for (_tid, t_dtype, _tn, _tc) in other_targets]
                if hashes is None:
                    native_ch = _lookup_native_content_hash(account_id, file_path, file_id)
                    native_hashes = _build_hashes_from_native_content_hash(drive_type, native_ch, file_size)
                    if native_hashes is not None:
                        # 若目标包含 115 且已有 sha1，仅拉取 128 KiB 算 pre_sha1/pre_md5，彻底避免整片下载
                        if "115" in target_dtypes and native_hashes.sha1 and not native_hashes.pre_sha1:
                            try:
                                u_pre, h_pre = _lazy_resolve_source_url()
                                pre_s1, pre_m5 = _fetch_pre_hashes_128k(u_pre, h_pre)
                                if pre_s1:
                                    native_hashes = cas_rapid_upload.FileHashes(
                                        size=native_hashes.size,
                                        md5=native_hashes.md5,
                                        sha1=native_hashes.sha1,
                                        sha256=native_hashes.sha256,
                                        pre_sha1=pre_s1,
                                        pre_md5=pre_m5,
                                        slice_md5=native_hashes.slice_md5,
                                    )
                            except Exception as pre_exc:
                                logger.debug("cas 128k pre_sha1 micro-fetch skipped path=%s err=%s", file_path, pre_exc)
                        all_targets_covered = (not target_dtypes) or all(
                            _hashes_cover_drive(native_hashes, td) for td in target_dtypes
                        )
                        any_target_covered = any(_hashes_cover_drive(native_hashes, td) for td in target_dtypes)
                        if all_targets_covered or (fast_compute_only and any_target_covered):
                            hashes = native_hashes
                            hash_origin = "native_content_hash"

                if hashes is None and fast_compute_only:
                    skipped_items += 1
                    _update_item_row(
                        conn,
                        item_id,
                        status="skipped",
                        stage="skipped_no_cached_hash",
                        stage_done=0,
                        stage_total=file_size,
                        last_error="已开启纯零流量模式（fast_compute_only），未命中本地哈希缓存且网盘原生哈希不足，已跳过流式下载",
                    )
                    _update_task_row(conn, task_id, skipped_items=skipped_items)
                    continue

                if hashes is None:
                    link = _resolve_link_for_item()
                    source_url = link.url
                    source_headers = dict(link.upstream_headers)

                    def _on_hash_progress(done: int, total: int) -> None:
                        _update_item_row(conn, item_id, stage="hash", stage_done=done, stage_total=total)

                    def _refresh_source_link() -> tuple[str, dict[str, str]]:
                        fresh_link = _resolve_link_for_item()
                        return fresh_link.url, dict(fresh_link.upstream_headers)

                    hashes = compute_stream_hashes(
                        _iter_source_stream_chunks(
                            source_url,
                            source_headers,
                            drive_key=drive_key,
                            expected_size=file_size,
                            refresh_fn=_refresh_source_link,
                            cancel_event=cancel_ev,
                            pause_event=pause_ev,
                        ),
                        expected_size=file_size,
                        progress_cb=_on_hash_progress,
                        cancel_event=cancel_ev,
                        pause_event=pause_ev,
                    )
                    save_cached_hashes(account_id, file_path, file_id, hashes)
                else:
                    stage_name = "hash_native_reused" if hash_origin == "native_content_hash" else "hash_cached"
                    _update_item_row(conn, item_id, stage=stage_name, stage_done=hashes.size or file_size, stage_total=hashes.size or file_size)

                # Stage 2: 跨盘零流量原生秒传探测
                _update_item_row(conn, item_id, stage="rapid_upload", stage_done=0, stage_total=max(1, len(other_targets)))
                sources: list[dict[str, Any]] = [
                    {
                        "drive": drive_key,
                        "drive_type": drive_type,
                        "account_id": int(account_id),
                        "fid": file_id,
                        "path": file_path,
                        "role": "origin",
                    }
                ]
                rapid_matched: list[str] = []
                rapid_probed: list[str] = []
                rapid_results: list[dict[str, object]] = []
                for idx, (t_id, t_dtype, t_name, t_cfg) in enumerate(other_targets, start=1):
                    if cancel_ev.is_set():
                        raise InterruptedError("CAS 任务已取消")
                    if t_dtype not in rapid_probed:
                        rapid_probed.append(t_dtype)
                    try:
                        ad = target_adapters.get(t_id)
                        if ad is None:
                            ad = AdapterFactory.create_adapter(t_dtype, config=t_cfg, account_name=t_name)
                            target_adapters[t_id] = ad
                        dst_dir = "/" + "/".join(p for p in [cas_root_dir.strip("/"), rel_dir.strip("/")] if p)
                        with acquire_account_write(
                            normalize_account_key(t_name),
                            paths=[dst_dir],
                            owner="native_cas",
                            wait_seconds=30.0,
                        ):
                            r_res = cas_rapid_upload.attempt_rapid_upload(
                                ad,
                                t_dtype,
                                parent_path=dst_dir,
                                file_name=file_name,
                                hashes=hashes,
                                source_url=source_url,
                                source_headers=source_headers,
                                source_url_resolver=_lazy_resolve_source_url,
                            )
                        rapid_results.append(
                            {
                                "account_id": int(t_id),
                                "drive_type": t_dtype,
                                "confidence": "protocol",
                                "matched": bool(r_res.matched),
                                "reused": bool(r_res.reused),
                                "file_id": str(r_res.file_id or ""),
                                "remote_path": str(r_res.remote_path or ""),
                                "reason": str(r_res.reason or ""),
                            }
                        )
                        if r_res.matched:
                            if t_dtype not in rapid_matched:
                                rapid_matched.append(t_dtype)
                            t_dkey = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(t_dtype, t_dtype)
                            replica_path = r_res.remote_path or f"{dst_dir.rstrip('/')}/{file_name}"
                            sources.append(
                                {
                                    "drive": t_dkey,
                                    "drive_type": t_dtype,
                                    "account_id": int(t_id),
                                    "fid": r_res.file_id,
                                    "path": replica_path,
                                    "role": "rapid_replica",
                                }
                            )
                            _write_back_rapid_replica_to_lsdir_cache(
                                account_id=int(t_id),
                                drive_type=t_dtype,
                                remote_path=replica_path,
                                file_id=str(r_res.file_id or ""),
                                file_name=file_name,
                                file_size=file_size,
                                hashes=hashes,
                            )
                    except AccountWriteBusyError as busy_exc:
                        logger.warning(
                            "cas rapid target=%s(%s) write busy, skipped: %s",
                            t_name,
                            t_dtype,
                            busy_exc,
                        )
                        rapid_results.append(
                            {
                                "account_id": int(t_id),
                                "drive_type": t_dtype,
                                "matched": False,
                                "reason": f"AccountWriteBusyError: {busy_exc}"[:200],
                            }
                        )
                    except Exception as rapid_exc:
                        logger.debug("cas rapid target=%s(%s) skipped: %s", t_dtype, t_id, rapid_exc)
                        rapid_results.append(
                            {
                                "account_id": int(t_id),
                                "drive_type": t_dtype,
                                "matched": False,
                                "reason": f"{type(rapid_exc).__name__}: {rapid_exc}"[:200],
                            }
                        )
                    _update_item_row(conn, item_id, stage="rapid_upload", stage_done=idx, stage_total=max(1, len(other_targets)))

                # Stage 3: 写入本地 .cas 描述文件（并尽力上传小文件至天翼 cas_root_dir）
                _update_item_row(conn, item_id, stage="write_cas", stage_done=0, stage_total=1)
                manifest = build_cas_manifest(name=file_name, rel_path=rel_path, hashes=hashes, sources=sources)
                manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
                local_cas = _safe_local_cas_path(cas_root_dir, rel_path)
                # P2-2 (M-23): 复用原子写盘 helper，避免并发读取半截 .cas 清单
                _atomic_write_json_file(local_cas, manifest)

                # 若源账号为天翼云盘，顺手把 ~500B .cas 写入网盘 cas_root_dir，与 STRM 扫描完全对齐
                if drive_type == "cloud189" and cas_root_dir:
                    try:
                        if src_adapter is None:
                            src_adapter = AdapterFactory.create_adapter(
                                drive_type,
                                config=src_account_cfg,
                                account_name=account_name,
                            )
                        remote_dir = "/" + "/".join(p for p in [cas_root_dir.strip("/"), rel_dir.strip("/")] if p)
                        with acquire_account_write(
                            normalize_account_key(account_name),
                            paths=[remote_dir],
                            owner="native_cas",
                            wait_seconds=30.0,
                        ):
                            parent_fid = cas_rapid_upload._ensure_remote_dir(src_adapter, remote_dir)
                            cloud189_upload.upload_stream(
                                src_adapter,
                                parent_folder_id=parent_fid,
                                file_name=f"{file_name}.cas",
                                file_size=len(manifest_bytes),
                                stream=io.BytesIO(manifest_bytes),
                                overwrite=True,
                            )
                        remote_cas_uploaded = True
                    except AccountWriteBusyError as up_busy:
                        logger.warning("cas cloud189 upload .cas skipped (busy): %s", up_busy)
                    except Exception as up_exc:
                        logger.debug("cas cloud189 upload .cas skipped (local cas_store ready): %s", up_exc)

                done_items += 1
                done_bytes += hashes.size or file_size
                rapid_detail_payload = json.dumps(
                    {
                        "probed_drives": rapid_probed,
                        "hit_drives": rapid_matched,
                        "results": rapid_results,
                    },
                    ensure_ascii=False,
                )
                item_update_kwargs: dict[str, Any] = {
                    "status": "done",
                    "stage": "done",
                    "stage_done": 1,
                    "stage_total": 1,
                    "last_error": "",
                    "error_class": "",
                    "rapid_drive_types": ",".join(rapid_matched),
                }
                if "rapid_detail_json" in _table_columns(conn, "dl302_cas_task_items"):
                    item_update_kwargs["rapid_detail_json"] = rapid_detail_payload
                _update_item_row(conn, item_id, **item_update_kwargs)
                _update_task_row(
                    conn,
                    task_id,
                    done_items=done_items,
                    failed_items=failed_items,
                    skipped_items=skipped_items,
                    done_bytes=done_bytes,
                )
            except InterruptedError:
                _update_item_row(conn, item_id, status="cancelled", stage="cancelled", last_error="任务已取消")
                break
            except Exception as item_exc:
                failed_items += 1
                last_error = f"{type(item_exc).__name__}: {item_exc}"[:500]
                err_cls = "network" if isinstance(item_exc, requests.RequestException) else "runtime"
                logger.warning("native cas item failed task=%s path=%s err=%s", task_id, file_path, last_error)
                _update_item_row(
                    conn,
                    item_id,
                    status="failed",
                    stage="failed",
                    last_error=last_error,
                    error_class=err_cls,
                )
                _update_task_row(
                    conn,
                    task_id,
                    done_items=done_items,
                    failed_items=failed_items,
                    skipped_items=skipped_items,
                    done_bytes=done_bytes,
                    last_error=last_error,
                )

        if cancel_ev.is_set():
            final_status = "cancelled"
        elif failed_items > 0 and done_items == 0:
            final_status = "failed"
        else:
            final_status = "done"
        _update_task_row(
            conn,
            task_id,
            status=final_status,
            done_items=done_items,
            failed_items=failed_items,
            skipped_items=skipped_items,
            done_bytes=done_bytes,
            last_error=last_error,
            finished_at=_now_iso(),
        )
        if remote_cas_uploaded and touched_rel_dirs:
            try:
                with SessionLocal() as db:
                    refresh_dl302_cas_output_directory_cache(
                        db,
                        drive_type=drive_type,
                        account=account_name,
                        task_id=task_id,
                        relative_dir_paths=sorted(touched_rel_dirs),
                    )
            except Exception as ref_exc:
                logger.debug("native cas post-refresh skipped: %s", ref_exc)
    except Exception as fatal_exc:
        err = f"{type(fatal_exc).__name__}: {fatal_exc}"[:500]
        logger.exception("native cas worker fatal error task=%s", task_id)
        _update_task_row(conn, task_id, status="failed", last_error=err, finished_at=_now_iso())
    finally:
        conn.close()
        with _RUNTIME_LOCK:
            _TASK_CONTROLS.pop(task_id, None)


def submit_native_cas_task(
    db,
    *,
    account: DriveAccount,
    base_paths: list[str],
    cas_root_dir: str,
    fast_compute: bool = False,
    fast_compute_only: bool = False,
    target_account_ids: list[int] | None = None,
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
    run_async: bool = True,
) -> dict[str, object]:
    account_id = int(account.id)
    drive_type = str(account.drive_type or "")
    account_name = str(account.name or "")
    files = _collect_target_files(
        db,
        account_id=account_id,
        base_paths=base_paths,
        dir_paths=dir_paths,
        file_paths=file_paths,
    )
    task_id = f"cas-{uuid.uuid4().hex[:16]}"
    now = _now_iso()
    total_bytes = sum(int(f["size"] or 0) for f in files)
    base_path_str = base_paths[0] if base_paths else "/"

    conn = _connect_db()
    try:
        task_cols = _table_columns(conn, "dl302_cas_tasks")
        item_cols = _table_columns(conn, "dl302_cas_task_items")
        options_payload = json.dumps(
            {
                "fast_compute": bool(fast_compute),
                "fast_compute_only": bool(fast_compute_only),
                "target_account_ids": [int(x) for x in (target_account_ids or []) if int(x) > 0],
                "cas_root_dir": cas_root_dir,
                "dir_paths": list(dir_paths or []),
                "file_paths": list(file_paths or []),
            },
            ensure_ascii=False,
        )
        t_cols = [
            "task_id", "drive_type", "account", "base_path", "status",
            "total_items", "done_items", "failed_items", "skipped_items",
            "total_bytes", "done_bytes", "current_item_id", "last_error",
            "created_at", "updated_at", "finished_at",
        ]
        t_vals: list[Any] = [
            task_id,
            drive_type,
            account_name,
            base_path_str,
            "done" if not files else "pending",
            len(files),
            0, 0, 0,
            total_bytes,
            0, 0, "",
            now,
            now,
            now if not files else None,
        ]
        if "options_json" in task_cols:
            t_cols.append("options_json")
            t_vals.append(options_payload)
        placeholders = ", ".join("?" for _ in t_cols)
        conn.execute(
            f"INSERT INTO dl302_cas_tasks ({', '.join(t_cols)}) VALUES ({placeholders})",
            t_vals,
        )

        include_item_ts = ("created_at" in item_cols) and ("updated_at" in item_cols)
        for f in files:
            f_size = int(f["size"] or 0)
            if include_item_ts:
                conn.execute(
                    """
                    INSERT INTO dl302_cas_task_items
                        (task_id, file_id, file_path, name, size, status, stage, stage_done, stage_total,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', 'queued', 0, ?, ?, ?)
                    """,
                    (task_id, f["file_id"], f["file_path"], f["name"], f_size, f_size, now, now),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO dl302_cas_task_items
                        (task_id, file_id, file_path, name, size, status, stage, stage_done, stage_total)
                    VALUES (?, ?, ?, ?, ?, 'pending', 'queued', 0, ?)
                    """,
                    (task_id, f["file_id"], f["file_path"], f["name"], f_size, f_size),
                )
        conn.commit()
        row = conn.execute("SELECT * FROM dl302_cas_tasks WHERE task_id = ?", (task_id,)).fetchone()
        task_dict = _row_to_task_dict(row)
    finally:
        conn.close()

    normalized_targets = [int(x) for x in (target_account_ids or []) if int(x) > 0] or None
    if files:
        with _RUNTIME_LOCK:
            _TASK_CONTROLS[task_id] = {"pause": threading.Event(), "cancel": threading.Event()}
        if run_async:
            _get_cas_exec_pool(_resolve_configured_cas_workers(db)).submit(
                _execute_cas_task_worker,
                task_id,
                account_id=account_id,
                drive_type=drive_type,
                account_name=account_name,
                base_paths=base_paths,
                cas_root_dir=cas_root_dir,
                fast_compute=bool(fast_compute or fast_compute_only),
                fast_compute_only=bool(fast_compute_only),
                target_account_ids=normalized_targets,
            )
        else:
            _execute_cas_task_worker(
                task_id,
                account_id=account_id,
                drive_type=drive_type,
                account_name=account_name,
                base_paths=base_paths,
                cas_root_dir=cas_root_dir,
                fast_compute=bool(fast_compute or fast_compute_only),
                fast_compute_only=bool(fast_compute_only),
                target_account_ids=normalized_targets,
            )
            return get_native_cas_task(task_id)
    return task_dict


def list_native_cas_tasks(*, drive_type: str, account: str, limit: int = 5) -> list[dict[str, object]]:
    conn = _connect_db()
    try:
        rows = conn.execute(
            "SELECT * FROM dl302_cas_tasks WHERE drive_type = ? AND account = ? ORDER BY id DESC LIMIT ?",
            (str(drive_type), str(account), max(1, int(limit or 5))),
        ).fetchall()
        return [_row_to_task_dict(r, conn=conn, include_detail=True) for r in rows]
    finally:
        conn.close()


def get_native_cas_task(task_id: str) -> dict[str, object]:
    conn = _connect_db()
    try:
        row = conn.execute("SELECT * FROM dl302_cas_tasks WHERE task_id = ?", (str(task_id or ""),)).fetchone()
        if row is None:
            raise not_found("DL302_CAS_TASK_NOT_FOUND", "CAS 任务不存在")
        return _row_to_task_dict(row, conn=conn, include_detail=True)
    finally:
        conn.close()


def list_native_cas_task_items(task_id: str) -> list[dict[str, object]]:
    conn = _connect_db()
    try:
        exists = conn.execute("SELECT 1 FROM dl302_cas_tasks WHERE task_id = ?", (str(task_id or ""),)).fetchone()
        if exists is None:
            raise not_found("DL302_CAS_TASK_NOT_FOUND", "CAS 任务不存在")
        rows = conn.execute(
            "SELECT * FROM dl302_cas_task_items WHERE task_id = ? ORDER BY id ASC",
            (str(task_id or ""),),
        ).fetchall()
        return [_row_to_item_dict(r, conn=conn) for r in rows]
    finally:
        conn.close()


def pause_native_cas_task(task_id: str) -> dict[str, object]:
    task = get_native_cas_task(task_id)
    with _RUNTIME_LOCK:
        ctrl = _TASK_CONTROLS.get(task_id)
        if ctrl is not None:
            ctrl["pause"].set()
    if str(task.get("status") or "").lower() in ("pending", "running"):
        conn = _connect_db()
        try:
            _update_task_row(conn, task_id, status="paused")
        finally:
            conn.close()
    return get_native_cas_task(task_id)


def resume_native_cas_task(task_id: str) -> dict[str, object]:
    task = get_native_cas_task(task_id)
    with _RUNTIME_LOCK:
        ctrl = _TASK_CONTROLS.get(task_id)
        if ctrl is not None:
            ctrl["pause"].clear()
    if ctrl is None and str(task.get("status") or "").lower() == "paused":
        # P2-2 (M-23): 进程重启后内存中已无存活 worker，禁止将任务伪改为 running 形成僵尸任务
        from app.core.errors import bad_request

        raise bad_request(
            "DL302_CAS_TASK_NOT_RESUMABLE",
            "进程已重启，原暂停的 CAS 任务无活跃工作线程可恢复，请重新提交（已算哈希缓存会自动秒复用）",
        )
    if str(task.get("status") or "").lower() == "paused":
        conn = _connect_db()
        try:
            _update_task_row(conn, task_id, status="running")
        finally:
            conn.close()
    return get_native_cas_task(task_id)


def cancel_native_cas_task(task_id: str) -> dict[str, object]:
    task = get_native_cas_task(task_id)
    with _RUNTIME_LOCK:
        ctrl = _TASK_CONTROLS.get(task_id)
        if ctrl is not None:
            ctrl["cancel"].set()
            ctrl["pause"].clear()
    if str(task.get("status") or "").lower() in ("pending", "running", "paused"):
        conn = _connect_db()
        try:
            _update_task_row(conn, task_id, status="cancelled", finished_at=_now_iso())
        finally:
            conn.close()
    try:
        background_job_manager.cancel("native_cas", str(task_id))
    except Exception as exc:
        logger.debug("cancel native_cas in background_job_manager ignored task_id=%s err=%s", task_id, exc)
    return get_native_cas_task(task_id)


def get_native_cas_engine_stats() -> dict[str, Any]:
    conn = _connect_db()
    try:
        cache_count = int(conn.execute("SELECT COUNT(*) FROM cas_hash_cache").fetchone()[0])
        task_count = int(conn.execute("SELECT COUNT(*) FROM dl302_cas_tasks").fetchone()[0])
        running_count = int(
            conn.execute("SELECT COUNT(*) FROM dl302_cas_tasks WHERE LOWER(status) IN ('pending', 'running', 'paused')").fetchone()[0]
        )
    finally:
        conn.close()
    store_dir = get_local_cas_store_dir(create=False)
    cas_file_count = sum(1 for _ in store_dir.rglob("*.cas")) if store_dir.exists() else 0
    return {
        "backend": "native" if is_native_cas_enabled() else "dl302",
        "native_enabled": is_native_cas_enabled(),
        "supported_source_drives": sorted(dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.keys()),
        "supported_rapid_drives": list(cas_rapid_upload.RAPID_UPLOAD_DRIVES),
        "hash_algorithms": ["md5", "sha1", "sha256", "pre_sha1_128k", "pre_md5_128k", "cloud189_slice_md5"],
        "hash_cache_entries": cache_count,
        "local_cas_files": cas_file_count,
        "total_tasks": task_count,
        "active_tasks": running_count,
    }


def list_native_cas_assets(
    db,
    *,
    filter_mode: str = "all",
    q: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """Batch 4 P1: 汇总本地 cas_store 全部 `.cas` 多源灾备资产、覆盖率与孤儿清单检测。"""
    store_dir = get_local_cas_store_dir(create=False)
    enabled_ids: set[int] = set(
        int(x)
        for x in db.execute(select(DriveAccount.id).where(DriveAccount.enabled.is_(True))).scalars().all()
    )
    eff_limit = max(1, min(500, int(limit or 100)))
    keyword = str(q or "").strip().lower()
    mode = str(filter_mode or "all").strip().lower()

    total_manifests = 0
    multi_source_count = 0
    single_source_count = 0
    orphan_count = 0
    by_drive: dict[str, int] = {}
    replica_by_drive: dict[str, int] = {}
    items: list[dict[str, Any]] = []

    if store_dir.exists():
        store_root = store_dir.resolve()
        for p in sorted(store_root.rglob("*.cas")):
            if not p.is_file():
                continue
            total_manifests += 1
            rel_store_path = str(p.relative_to(store_root)).replace("\\", "/")
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.debug("parse cas asset failed path=%s err=%s", rel_store_path, exc)
                orphan_count += 1
                if mode in ("all", "orphan") and (not keyword or keyword in rel_store_path.lower()):
                    if len(items) < eff_limit:
                        items.append(
                            {
                                "store_rel_path": rel_store_path,
                                "rel_path": rel_store_path,
                                "name": p.name,
                                "size": 0,
                                "source_count": 0,
                                "active_source_count": 0,
                                "origin_drive": "",
                                "drives": [],
                                "replica_drives": [],
                                "is_orphan": True,
                                "orphan_reason": "JSON 清单损坏",
                                "updated_at": None,
                            }
                        )
                continue

            sources = [s for s in (data.get("sources") or []) if isinstance(s, dict)]
            active_sources = [
                s for s in sources if (int(s.get("account_id") or 0) in enabled_ids) or (int(s.get("account_id") or 0) <= 0)
            ]
            drives: list[str] = []
            replica_drives: list[str] = []
            origin_drive = ""
            for src in sources:
                d_label = str(src.get("drive_type") or src.get("drive") or "").strip()
                if not d_label:
                    continue
                if d_label not in drives:
                    drives.append(d_label)
                    by_drive[d_label] = int(by_drive.get(d_label, 0)) + 1
                role = str(src.get("role") or "").strip()
                if role == "origin" and not origin_drive:
                    origin_drive = d_label
                elif role == "rapid_replica" or src.get("rapid_uploaded"):
                    if d_label not in replica_drives:
                        replica_drives.append(d_label)
                        replica_by_drive[d_label] = int(replica_by_drive.get(d_label, 0)) + 1

            is_orphan = len(active_sources) == 0
            if is_orphan:
                orphan_count += 1
            elif len(active_sources) >= 2:
                multi_source_count += 1
            else:
                single_source_count += 1

            rel_path = str(data.get("rel_path") or rel_store_path)
            name = str(data.get("name") or PurePosixPath(rel_path).name)
            if mode == "multi" and (is_orphan or len(active_sources) < 2):
                continue
            if mode == "single" and (is_orphan or len(active_sources) != 1):
                continue
            if mode == "orphan" and not is_orphan:
                continue
            if keyword and keyword not in rel_path.lower() and keyword not in name.lower():
                continue
            if len(items) < eff_limit:
                items.append(
                    {
                        "store_rel_path": rel_store_path,
                        "rel_path": rel_path,
                        "name": name,
                        "size": int(data.get("size") or 0),
                        "source_count": len(sources),
                        "active_source_count": len(active_sources),
                        "origin_drive": origin_drive or (drives[0] if drives else ""),
                        "drives": drives,
                        "replica_drives": replica_drives,
                        "is_orphan": is_orphan,
                        "orphan_reason": "无已启用源账号" if is_orphan else "",
                        "updated_at": data.get("updated_at"),
                    }
                )

    coverage_ratio = round(multi_source_count / total_manifests, 4) if total_manifests > 0 else 0.0
    return {
        "ok": True,
        "summary": {
            "total_manifests": total_manifests,
            "multi_source_count": multi_source_count,
            "single_source_count": single_source_count,
            "orphan_count": orphan_count,
            "coverage_ratio": coverage_ratio,
            "by_drive": by_drive,
            "replica_by_drive": replica_by_drive,
        },
        "items": items,
        "total_matched": len(items),
    }


def cleanup_orphan_cas_manifests(db, *, dry_run: bool = True) -> dict[str, Any]:
    """清理 cas_store 中全部源账号均已删除/禁用或清单损坏的孤儿 `.cas` 文件。"""
    store_dir = get_local_cas_store_dir(create=False)
    if not store_dir.exists():
        return {"ok": True, "dry_run": bool(dry_run), "orphan_count": 0, "deleted": 0, "paths": []}
    report = list_native_cas_assets(db, filter_mode="orphan", limit=500)
    orphan_items = report.get("items") or []
    paths = [str(it.get("store_rel_path") or "") for it in orphan_items if it.get("store_rel_path")]
    deleted = 0
    if not dry_run:
        store_root = store_dir.resolve()
        for rel in paths:
            target = (store_root / rel).resolve()
            if not target.is_relative_to(store_root) or target.suffix.lower() != ".cas":
                continue
            try:
                if target.is_file():
                    target.unlink()
                    deleted += 1
            except OSError as exc:
                logger.warning("delete orphan cas manifest failed path=%s err=%s", rel, exc)
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "orphan_count": len(paths),
        "deleted": deleted,
        "paths": paths[:50],
        "message": (
            f"[预览] 发现 {len(paths)} 份孤儿 .cas 清单"
            if dry_run
            else f"已安全清理 {deleted} / {len(paths)} 份孤儿 .cas 清单"
        ),
    }


def dry_run_native_cas_rapid_probe(
    db,
    *,
    account: DriveAccount,
    file_path: str,
    target_account_ids: list[int] | None = None,
    allow_stream_hash: bool = False,
    hashes_override: dict[str, str] | None = None,
    file_size_override: int | None = None,
) -> dict[str, Any]:
    """v2.36.2: 单文件只读秒传试算（严格不创建任务行、不写 .cas、不在目标网盘建目录或落文件）。"""
    from app.services.drive_accounts import resolve_drive_account_config

    clean_path = "/" + str(file_path or "").strip().lstrip("/")
    if clean_path == "/":
        raise bad_request("DL302_CAS_INVALID_ARGUMENT", "file_path 不能为空")
    file_name = PurePosixPath(clean_path).name
    account_id = int(account.id)
    drive_type = str(account.drive_type or "").strip()
    drive_key = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(drive_type, drive_type)

    # 1) 从 lsdir 缓存查 file_id / size（纯只读）
    cache_row = db.execute(
        select(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == account_id,
            DriveAccountLsdirCache.full_path == clean_path,
            DriveAccountLsdirCache.is_dir.is_(False),
        )
    ).scalars().first()
    file_id = str(getattr(cache_row, "fid", "") or "")
    file_size = int(file_size_override or getattr(cache_row, "size", 0) or 0)

    # 2) 解析哈希指纹（优先本账号缓存；跨账号命中标注 confidence="low"，并在允许抽样时用前 128 KiB pre_md5 验明正身）
    hashes_obj: cas_rapid_upload.FileHashes | None = None
    hash_source = "missing"
    hash_confidence = "none"
    if isinstance(hashes_override, dict) and any(str(v or "").strip() for v in hashes_override.values()):
        hashes_obj = cas_rapid_upload.FileHashes(
            size=max(0, int(file_size or 0)),
            md5=str(hashes_override.get("md5") or "").strip().lower(),
            sha1=str(hashes_override.get("sha1") or "").strip().lower(),
            sha256=str(hashes_override.get("sha256") or "").strip().lower(),
            pre_sha1=str(hashes_override.get("pre_sha1") or "").strip().lower(),
            pre_md5=str(hashes_override.get("pre_md5") or "").strip().lower(),
            slice_md5=str(hashes_override.get("slice_md5") or hashes_override.get("md5") or "").strip().lower(),
        )
        hash_source = "input"
        hash_confidence = "high"
    else:
        cached, cached_src = lookup_cached_hashes_with_source(
            account_id,
            clean_path,
            file_id,
            file_size,
            allow_cross_account=True,
            strict_cross_account=False,
        )
        if cached is not None:
            if cached_src == "cache":
                hashes_obj = cached
                hash_source = "cache"
                hash_confidence = "high"
            elif cached_src == "cross_account_cache":
                # D-28: 跨账号仅同路径同体积命中默认 confidence="low"；若允许抽样读前 128 KiB pre_md5 核验
                verified: bool | None = None
                if allow_stream_hash and cached.pre_md5:
                    media_roots: list[str] = []
                    try:
                        media_roots = extract_dl302_cas_base_paths(account)
                    except Exception as exc:
                        logger.debug("rapid dry-run resolve media_roots skipped: %s", exc)
                    rel_path = _rel_media_path(clean_path, media_roots or ["/"])
                    try:
                        try:
                            ln = dl2_redirect.resolve_direct_link(db, drive_key, rel_path)
                        except dl2_redirect.Dl2PathNotFoundError:
                            alt = clean_path.lstrip("/")
                            ln = dl2_redirect.resolve_direct_link(db, drive_key, alt) if (alt and alt != rel_path) else None
                        if ln is not None:
                            verified = _verify_pre_md5_sample(ln.url, dict(ln.upstream_headers), cached.pre_md5)
                    except Exception as exc:
                        logger.debug("rapid dry-run cross-account pre_md5 verify skipped: %s", exc)
                if verified is True:
                    hashes_obj = cached
                    hash_source = "cross_account_verified"
                    hash_confidence = "high"
                elif verified is False:
                    # 前 128 KiB 明确不一致：绝不复用，交由下方流式重算
                    hashes_obj = None
                    hash_source = "missing"
                    hash_confidence = "none"
                else:
                    # 只读试算下保留候选但显式标 low，绝不伪装权威指纹
                    hashes_obj = cached
                    hash_source = "cross_account_cache"
                    hash_confidence = "low"
            if hashes_obj is not None and file_size <= 0:
                file_size = int(hashes_obj.size or 0)
        if hashes_obj is None and allow_stream_hash:
            media_roots = []
            try:
                media_roots = extract_dl302_cas_base_paths(account)
            except Exception as exc:
                logger.debug("rapid dry-run resolve media_roots skipped: %s", exc)
            rel_path = _rel_media_path(clean_path, media_roots or ["/"])

            def _resolve_once() -> dl2_redirect.DirectLink:
                try:
                    return dl2_redirect.resolve_direct_link(db, drive_key, rel_path)
                except dl2_redirect.Dl2PathNotFoundError:
                    alt = clean_path.lstrip("/")
                    if alt and alt != rel_path:
                        return dl2_redirect.resolve_direct_link(db, drive_key, alt)
                    raise

            link = _resolve_once()
            hashes_obj = compute_stream_hashes(
                _iter_source_stream_chunks(
                    link.url,
                    dict(link.upstream_headers),
                    drive_key=drive_key,
                    expected_size=file_size,
                    refresh_fn=lambda: ((ln := _resolve_once()).url, dict(ln.upstream_headers)),
                ),
                expected_size=file_size,
            )
            file_size = int(hashes_obj.size or file_size)
            hash_source = "stream"
            hash_confidence = "high"

    # 3) 检查本地 cas_store 中是否已存在 .cas 副本记录（只读）
    existing_cas_replicas: list[str] = []
    try:
        dl302_cfg = load_dl302_config(get_or_create_dl302_setting(db))
        cas_root = str(dl302_cfg.get("cas_root_dir") or "/cas")
        media_roots = extract_dl302_cas_base_paths(account)
        rel_path = _rel_media_path(clean_path, media_roots or ["/"])
        local_cas = _safe_local_cas_path(cas_root, rel_path)
        if local_cas.exists():
            m = json.loads(local_cas.read_text(encoding="utf-8"))
            for src in (m.get("sources") or []):
                if isinstance(src, dict) and src.get("role") == "rapid_replica":
                    dt = str(src.get("drive_type") or src.get("drive") or "").strip()
                    if dt and dt not in existing_cas_replicas:
                        existing_cas_replicas.append(dt)
    except Exception as exc:
        logger.debug("rapid dry-run read existing .cas skipped: %s", exc)

    # 4) 选取目标网盘账号并逐一执行严格只读试算
    wanted_ids = {int(x) for x in (target_account_ids or []) if int(x) > 0}
    all_accounts = db.execute(
        select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
    ).scalars().all()
    targets_to_probe: list[DriveAccount] = []
    for acc in all_accounts:
        if wanted_ids:
            if int(acc.id) in wanted_ids:
                targets_to_probe.append(acc)
        else:
            if int(acc.id) != account_id and str(acc.drive_type) in cas_rapid_upload.RAPID_UPLOAD_DRIVES:
                targets_to_probe.append(acc)

    target_outs: list[dict[str, Any]] = []
    rapid_hit_drives: list[str] = []
    rapid_ready_drives: list[str] = []
    rapid_probed_drives: list[str] = []

    if hashes_obj is None:
        return {
            "ok": True,
            "read_only": True,
            "file_created": False,
            "account_id": account_id,
            "drive_type": drive_type,
            "file_path": clean_path,
            "file_name": file_name,
            "size": file_size,
            "hash_source": "missing",
            "hash_confidence": "none",
            "hashes": None,
            "rapid_hit_drives": [],
            "rapid_ready_drives": [],
            "rapid_probed_drives": [],
            "existing_cas_replicas": existing_cas_replicas,
            "targets": [],
            "message": "该文件尚未在 cas_hash_cache 中计算指纹；可传 allow_stream_hash=true 内存流式计算，或直接提供 hashes 字段进行只读秒传试算",
        }

    for t_acc in targets_to_probe:
        t_id = int(t_acc.id)
        t_dtype = str(t_acc.drive_type or "").strip()
        if t_dtype and t_dtype not in rapid_probed_drives:
            rapid_probed_drives.append(t_dtype)
        try:
            t_cfg = resolve_drive_account_config(t_acc)
            ad = AdapterFactory.create_adapter(t_dtype, config=t_cfg, account_name=str(t_acc.name or ""))
            probe = cas_rapid_upload.probe_rapid_upload_readonly(
                ad,
                t_dtype,
                file_name=file_name,
                hashes=hashes_obj,
            )
            conf = (
                "protocol"
                if probe.probe_mode == "protocol_check_only"
                else ("precheck" if probe.probe_mode == "read_only_precheck" else "unsupported")
            )
            if probe.probe_mode == "protocol_check_only" and probe.matched is True and t_dtype not in rapid_hit_drives:
                rapid_hit_drives.append(t_dtype)
            elif probe.probe_mode == "read_only_precheck" and probe.ready and t_dtype not in rapid_ready_drives:
                rapid_ready_drives.append(t_dtype)
            target_outs.append(
                {
                    "account_id": t_id,
                    "drive_type": t_dtype,
                    "probe_mode": probe.probe_mode,
                    "confidence": conf,
                    "matched": probe.matched,
                    "ready": bool(probe.ready),
                    "file_created": False,
                    "required_hashes": list(probe.required_hashes),
                    "missing_hashes": list(probe.missing_hashes),
                    "reason": probe.reason,
                }
            )
        except Exception as exc:
            logger.debug("rapid dry-run target=%s(%s) err=%s", t_dtype, t_id, exc)
            target_outs.append(
                {
                    "account_id": t_id,
                    "drive_type": t_dtype,
                    "probe_mode": "read_only_precheck",
                    "confidence": "precheck",
                    "matched": None,
                    "ready": False,
                    "file_created": False,
                    "required_hashes": list(cas_rapid_upload._DRIVE_REQUIRED_HASHES.get(t_dtype, ())),
                    "missing_hashes": [],
                    "reason": f"初始化适配器失败：{type(exc).__name__}: {exc}"[:200],
                }
            )

    return {
        "ok": True,
        "read_only": True,
        "file_created": False,
        "account_id": account_id,
        "drive_type": drive_type,
        "file_path": clean_path,
        "file_name": file_name,
        "size": file_size,
        "hash_source": hash_source,
        "hash_confidence": hash_confidence,
        "hashes": _format_truncated_hashes(hashes_obj),
        "rapid_hit_drives": rapid_hit_drives,
        "rapid_ready_drives": rapid_ready_drives,
        "rapid_probed_drives": rapid_probed_drives,
        "existing_cas_replicas": existing_cas_replicas,
        "targets": target_outs,
        "message": (
            f"只读秒传试算完成（未落盘，hash_source={hash_source}, confidence={hash_confidence}）：探测 {len(target_outs)} 个目标账号，"
            f"协议级确认命中 {len(rapid_hit_drives)} 类、只读预检就绪 {len(rapid_ready_drives)} 类"
            + ("（跨账号缓存未经内容抽样核验，仅供参考；正式落盘前需流式校验）" if hash_confidence == "low" else "")
        ),
    }


# ---------------------------------------------------------------- 旧版 CASX `.cas` 哈希侧车解析、按需转换与批量迁移

_CAS_SIDECAR_MAX_BYTES = 131072


def parse_cas_sidecar_bytes(raw_bytes: bytes) -> dict[str, Any] | None:
    """解析云端或本地 `.cas` 文件字节流：同时兼容 cloudautostrm 标准 JSON 清单与旧版 CASX base64 哈希侧车。"""
    import base64

    if not raw_bytes:
        return None
    text = raw_bytes[:_CAS_SIDECAR_MAX_BYTES].decode("utf-8", errors="replace").strip().lstrip("\ufeff")
    if not text:
        return None

    parsed: Any = None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            logger.debug("parse plain json cas sidecar failed: %s", exc)
    if parsed is None:
        compact = "".join(text.split())
        pad = (-len(compact)) % 4
        try:
            decoded = base64.b64decode(compact + ("=" * pad), validate=False)
            parsed = json.loads(decoded.decode("utf-8", errors="replace").strip())
        except Exception as exc:
            logger.debug("parse base64 cas sidecar failed: %s", exc)
            return None

    if not isinstance(parsed, dict):
        return None
    sources = parsed.get("sources")
    if isinstance(sources, list) and any(isinstance(s, dict) for s in sources):
        return {
            "format": "native_manifest",
            "manifest": parsed,
        }

    sha256_val = str(parsed.get("sha256") or parsed.get("content_hash") or parsed.get("contentHash") or "").strip().lower()
    md5_val = str(parsed.get("md5") or "").strip().lower()
    sha1_val = str(parsed.get("sha1") or "").strip().lower()
    slice_md5_val = str(parsed.get("sliceMd5") or parsed.get("slice_md5") or "").strip().lower()
    size_val = int(parsed.get("size") or parsed.get("file_size") or 0)
    name_val = str(parsed.get("name") or parsed.get("file_name") or "").strip()

    if sha256_val or md5_val or sha1_val:
        hashes = cas_rapid_upload.FileHashes(
            size=size_val,
            md5=md5_val,
            sha1=sha1_val,
            sha256=sha256_val,
            pre_sha1=str(parsed.get("pre_sha1") or "").strip().lower(),
            pre_md5=str(parsed.get("pre_md5") or "").strip().lower(),
            slice_md5=slice_md5_val,
        )
        return {
            "format": "legacy_casx_hash",
            "raw": parsed,
            "name": name_val,
            "size": size_val,
            "hashes": hashes,
        }
    return None


def has_playable_local_cas_manifest(rel_path: str, *, cas_root_dir: str = "") -> bool:
    """快速判断给定路径在本地 cas_store 中是否已有含非空 sources 的标准播放清单。"""
    manifest = read_local_cas_manifest(rel_path, cas_root_dir=cas_root_dir)
    if not isinstance(manifest, dict):
        return False
    sources = manifest.get("sources")
    return isinstance(sources, list) and any(isinstance(s, dict) for s in sources)


def _fetch_cloud_cas_sidecar_bytes(
    db,
    acc: DriveAccount,
    dkey: str,
    *,
    norm: str,
    fid: str,
    candidates: list[str],
    matched_cloud_path: str,
    error_out: list[str] | None = None,
) -> tuple[bytes | None, str]:
    """从已定位的云端账号与 fid 下载微小 `.cas` 侧车（限 128 KB），失败时记录真实原因绝不伪报未命中。"""
    acc_label = f"{getattr(acc, 'name', '') or acc.id}({dkey})"
    try:
        link = dl2_redirect._resolve_drive_link(
            db,
            acc,
            dkey,
            norm,
            cached_fid=fid,
            candidates=candidates,
        )
        req_headers = dict(link.upstream_headers or ())
        req_headers.setdefault("Range", f"bytes=0-{_CAS_SIDECAR_MAX_BYTES - 1}")
        with requests.get(link.url, headers=req_headers, stream=True, timeout=15) as resp:
            if resp.status_code not in (200, 206):
                msg = f"{acc_label}: HTTP {resp.status_code}"
                logger.warning("download cloud .cas sidecar non-2xx acc=%s path=%s status=%s", acc.id, norm, resp.status_code)
                if error_out is not None:
                    error_out.append(msg)
                return None, ""
            chunks: list[bytes] = []
            got = 0
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                need = _CAS_SIDECAR_MAX_BYTES - got
                if need <= 0:
                    break
                chunks.append(chunk[:need])
                got += min(len(chunk), need)
                if got >= _CAS_SIDECAR_MAX_BYTES:
                    break
            raw = b"".join(chunks)
            if raw:
                return raw, matched_cloud_path or (candidates[0] if candidates else f"/{norm}")
            msg = f"{acc_label}: 响应体为空"
            logger.warning("download cloud .cas sidecar empty acc=%s path=%s", acc.id, norm)
            if error_out is not None:
                error_out.append(msg)
            return None, ""
    except Exception as exc:
        msg = f"{acc_label}: {type(exc).__name__}: {str(exc)[:120]}"
        logger.warning("download cloud .cas sidecar failed acc=%s path=%s err=%s", acc.id, norm, exc)
        if error_out is not None:
            error_out.append(msg)
        return None, ""


def _download_small_cloud_cas_bytes(
    db,
    *,
    clean_path: str,
    preferred_drive: str = "",
    cas_root_dir: str = "",
    known_account_id: int | None = None,
    known_fid: str = "",
    known_full_path: str = "",
    error_out: list[str] | None = None,
) -> tuple[bytes | None, DriveAccount | None, str]:
    """按 lsdir 缓存定位并下载云端微小 `.cas` 侧车文件（限 128 KB），支持直传已知缓存项与 cas_root_dir 兜底。"""
    norm = str(clean_path or "").strip().strip("/")
    if not norm:
        return None, None, ""
    if not norm.lower().endswith(".cas"):
        norm = f"{norm}.cas"
    eff_cas_root = str(cas_root_dir or "cas").strip().strip("/") or "cas"

    accounts = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    acc_by_id = {int(a.id): a for a in accounts}
    tried_direct: tuple[int, str] | None = None

    # 1) 优先直达调用方已知的 (account_id, fid, full_path)，避免 migrate-legacy 剥离 cas/ 前缀后二次查缓存失配
    if known_account_id and str(known_fid or "").strip():
        direct_acc = acc_by_id.get(int(known_account_id))
        if direct_acc is not None:
            direct_dkey = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(str(direct_acc.drive_type or "").strip())
            if direct_dkey:
                direct_path = "/" + str(known_full_path or norm).strip().lstrip("/")
                tried_direct = (int(direct_acc.id), str(known_fid).strip())
                raw, cloud_p = _fetch_cloud_cas_sidecar_bytes(
                    db,
                    direct_acc,
                    direct_dkey,
                    norm=norm,
                    fid=str(known_fid).strip(),
                    candidates=[direct_path],
                    matched_cloud_path=direct_path,
                    error_out=error_out,
                )
                if raw:
                    return raw, direct_acc, cloud_p

    ordered_accounts = sorted(
        accounts,
        key=lambda a: (
            0 if dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(str(a.drive_type or ""), "") == preferred_drive else 1,
            int(getattr(a, "priority", 0) or 0),
            int(a.id),
        ),
    )

    for acc in ordered_accounts:
        dkey = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(str(acc.drive_type or "").strip())
        if not dkey:
            continue
        cands = list(dl2_redirect._candidate_drive_paths(acc, norm))
        # Major-4 兜底：当账号 media_base_path 未含 /{cas_root_dir} 时补拼 /{cas_root_dir}/{norm}
        cas_prefixed = f"/{eff_cas_root}/{norm}"
        if not norm.lower().startswith(f"{eff_cas_root.lower()}/") and cas_prefixed not in cands:
            cands.append(cas_prefixed)
        if known_full_path:
            kfp = "/" + str(known_full_path).strip().lstrip("/")
            if kfp not in cands:
                cands.insert(0, kfp)
        fid, is_dir, _size = dl2_redirect._lookup_cached_meta(db, int(acc.id), cands)
        if not fid or is_dir:
            continue
        if tried_direct == (int(acc.id), str(fid)):
            continue
        matched_cloud_path = ""
        try:
            hit_row = (
                db.execute(
                    select(DriveAccountLsdirCache.full_path).where(
                        DriveAccountLsdirCache.account_id == int(acc.id),
                        DriveAccountLsdirCache.fid == str(fid),
                        DriveAccountLsdirCache.is_dir.is_(False),
                    )
                )
                .scalars()
                .first()
            )
            if hit_row:
                matched_cloud_path = str(hit_row)
        except Exception as exc:
            logger.debug("lookup matched cloud cas path failed acc=%s fid=%s err=%s", acc.id, fid, exc)
        raw, cloud_p = _fetch_cloud_cas_sidecar_bytes(
            db,
            acc,
            dkey,
            norm=norm,
            fid=str(fid),
            candidates=cands,
            matched_cloud_path=matched_cloud_path,
            error_out=error_out,
        )
        if raw:
            return raw, acc, cloud_p
    return None, None, ""


_DEFAULT_DOWNLOAD_SMALL_CLOUD_CAS_BYTES = _download_small_cloud_cas_bytes


def _strip_account_media_prefix(acc: DriveAccount | None, path_val: str) -> str:
    """剥离账号的 `strm_scan_path` / `lsdir_cache_path` / `cas_base_path` 前缀，使 cas_store 路径与 .strm / /dl/auto 对齐。"""
    clean = str(path_val or "").strip().strip("/")
    if not clean or acc is None:
        return clean
    base_paths: list[str] = []
    for getter in (
        extract_dl302_strm_scan_base_paths,
        extract_dl302_cache_base_paths,
        extract_dl302_cas_base_paths,
    ):
        try:
            for bp in getter(acc) or []:
                nb = str(bp or "").strip().strip("/")
                if nb and nb not in base_paths:
                    base_paths.append(nb)
        except Exception as exc:
            logger.debug("extract account base paths failed acc=%s err=%s", getattr(acc, "id", 0), exc)
    if not base_paths:
        return clean
    return _rel_media_path(f"/{clean}", [f"/{b}" for b in base_paths])


def resolve_or_convert_legacy_cas_from_cloud(
    db,
    clean_path: str,
    *,
    cas_root_dir: str = "",
    preferred_drive: str = "",
    allow_rapid_materialize: bool = True,
    adapter_cache: dict[int, Any] | None = None,
    known_account_id: int | None = None,
    known_fid: str = "",
    known_full_path: str = "",
    force_refresh: bool = False,
    allowed_drive_keys: set[str] | None = None,
    exclude_account_ids: Iterable[int] | None = None,
) -> dict[str, Any]:
    """当本地 cas_store 缺失或强制刷新时，拉取云端 `.cas` 并兼容解析标准清单或旧版 CASX 哈希侧车（支持同盘/跨盘秒传生成可播放 sources）。"""
    eff_cas_root = str(cas_root_dir or "cas").strip().strip("/") or "cas"
    lock_key = _strip_cas_root_prefix(clean_path, eff_cas_root) or str(clean_path or "").strip().strip("/")
    if lock_key.lower().endswith(".cas"):
        lock_key = lock_key[:-4]
    excluded_set = {int(x) for x in (exclude_account_ids or ()) if x is not None and int(x) > 0}
    norm_allowed = (
        {dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(str(x).strip().lower(), str(x).strip().lower()) for x in allowed_drive_keys if str(x).strip()}
        if allowed_drive_keys is not None
        else None
    )

    with _acquire_legacy_cas_lock(lock_key):
        # 锁内二次检查本地清单：防止并发 HEAD + Range 重复触发秒传建副本（force_refresh=True 时跳过缓存直拉云端）
        if not force_refresh:
            existing_manifest = read_local_cas_manifest(lock_key, cas_root_dir=eff_cas_root)
            if existing_manifest is not None:
                return {
                    "ok": True,
                    "format": "local_manifest_cached",
                    "manifest": existing_manifest,
                    "sources_count": len(existing_manifest.get("sources") or []),
                }

        download_errors: list[str] = []
        if _download_small_cloud_cas_bytes is _DEFAULT_DOWNLOAD_SMALL_CLOUD_CAS_BYTES:
            raw, owner_acc, cloud_path = _download_small_cloud_cas_bytes(
                db,
                clean_path=clean_path,
                preferred_drive=preferred_drive,
                cas_root_dir=eff_cas_root,
                known_account_id=known_account_id,
                known_fid=known_fid,
                known_full_path=known_full_path,
                error_out=download_errors,
            )
        else:
            raw, owner_acc, cloud_path = _download_small_cloud_cas_bytes(
                db,
                clean_path=clean_path,
                preferred_drive=preferred_drive,
            )
        if not raw:
            if download_errors:
                return {
                    "ok": False,
                    "format": "download_failed",
                    "reason": f"已定位云端 .cas 文件，但下载侧车失败：{'；'.join(download_errors[:3])}",
                }
            return {"ok": False, "format": "not_found", "reason": "云端目录缓存中也未找到该 .cas 文件"}

        parsed = parse_cas_sidecar_bytes(raw)
        if not parsed:
            return {"ok": False, "format": "invalid", "reason": "云端 .cas 文件既非标准 JSON 清单也非可识别的 base64 哈希侧车"}

        stripped_acc = _strip_account_media_prefix(owner_acc, clean_path) or str(clean_path or "").strip().strip("/")
        norm_rel = _strip_cas_root_prefix(stripped_acc, eff_cas_root) or stripped_acc

        # 剥离账号媒体前缀后再查一次本地清单，保证完全幂等
        if not force_refresh:
            existing_after_strip = read_local_cas_manifest(norm_rel, cas_root_dir=eff_cas_root)
            if existing_after_strip is not None:
                return {
                    "ok": True,
                    "format": "local_manifest_cached",
                    "manifest": existing_after_strip,
                    "sources_count": len(existing_after_strip.get("sources") or []),
                }

        if parsed["format"] == "native_manifest":
            manifest = parsed["manifest"]
            try:
                existing_file, _ = _locate_local_cas_manifest_file(clean_path, cas_root_dir=cas_root_dir)
                local_file = existing_file or _safe_local_cas_path(eff_cas_root, norm_rel)
                _atomic_write_json_file(local_file, manifest)
            except OSError as exc:
                logger.debug("cache cloud native cas manifest locally skipped path=%s err=%s", norm_rel, exc)
            return {"ok": True, "format": "native_manifest", "manifest": manifest}

        hashes: cas_rapid_upload.FileHashes = parsed["hashes"]
        file_name = str(parsed.get("name") or PurePosixPath(norm_rel).stem or "media.mkv").strip()
        if file_name.lower().endswith(".cas"):
            file_name = file_name[:-4]
        file_size = int(parsed.get("size") or 0)

        if not allow_rapid_materialize:
            return {
                "ok": False,
                "format": "legacy_casx_hash",
                "name": file_name,
                "size": file_size,
                "sha256": hashes.sha256,
                "reason": "检测到旧版 CASX 哈希侧车（仅含 sha256/size，缺少 sources）",
            }

        # 用旧版 CASX 侧车里的哈希，向已启用的兼容网盘按需秒传落地真实视频文件（明确包含并优先源账号本身，例如移动 139 本盘 SHA256 秒传）
        enabled_accounts = (
            db.execute(
                select(DriveAccount)
                .where(DriveAccount.enabled.is_(True))
                .order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
            )
            .scalars()
            .all()
        )
        owner_acc_id = int(owner_acc.id) if owner_acc is not None else -1
        ordered_targets = sorted(
            enabled_accounts,
            key=lambda a: (
                0 if int(a.id) == owner_acc_id else 1,
                0 if dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(str(a.drive_type or ""), "") == preferred_drive else 1,
                0 if str(a.drive_type or "").strip() == "cloud139" else 1,
                int(getattr(a, "priority", 0) or 0),
                int(a.id),
            ),
        )
        sources: list[dict[str, Any]] = []
        tried_drives: list[str] = []
        tried_details: list[str] = []
        rel_parent = str(PurePosixPath(norm_rel).parent).strip(".")
        dst_dir = "/" + "/".join(p for p in [eff_cas_root, "_legacy_casx", rel_parent.strip("/")] if p)

        from app.extensions.runtime.adapter_registry import AdapterRegistry

        for acc in ordered_targets:
            t_dtype = str(acc.drive_type or "").strip()
            if t_dtype not in cas_rapid_upload.RAPID_UPLOAD_DRIVES:
                continue
            dkey = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(t_dtype, t_dtype)
            if norm_allowed is not None and dkey not in norm_allowed:
                continue
            aid = int(acc.id)
            if aid in excluded_set:
                continue
            req_hashes = cas_rapid_upload._DRIVE_REQUIRED_HASHES.get(t_dtype, ())
            if not req_hashes or any(not getattr(hashes, h, "") for h in req_hashes):
                continue
            acc_name = str(acc.name or "")
            tried_drives.append(f"{acc_name}({t_dtype})")
            try:
                ad = adapter_cache.get(aid) if adapter_cache is not None else None
                if ad is None:
                    t_cfg = AdapterRegistry.parse_config_json(t_dtype, acc.config_json, acc.cookie)
                    ad = AdapterFactory.create_adapter(t_dtype, config=t_cfg, account_name=acc_name)
                    if not getattr(ad, "is_active", False):
                        init_fn = getattr(ad, "init", None)
                        if callable(init_fn):
                            init_fn()
                    if adapter_cache is not None:
                        adapter_cache[aid] = ad
                try:
                    if force_refresh:
                        r_res = cas_rapid_upload.attempt_rapid_upload(
                            ad,
                            t_dtype,
                            parent_path=dst_dir,
                            file_name=file_name,
                            hashes=hashes,
                            dedupe=False,
                        )
                    else:
                        r_res = cas_rapid_upload.attempt_rapid_upload(
                            ad,
                            t_dtype,
                            parent_path=dst_dir,
                            file_name=file_name,
                            hashes=hashes,
                        )
                finally:
                    if force_refresh:
                        AdapterFactory.clear_cache(drive_type=t_dtype, account_name=acc_name)
                # 仅收录秒传落地后的真实视频文件（严禁把 572B 的 .cas 侧车本身塞入 sources）
                if r_res.matched and r_res.file_id:
                    sources.append(
                        {
                            "drive": dkey,
                            "drive_type": t_dtype,
                            "account_id": aid,
                            "account_name": acc_name,
                            "fid": str(r_res.file_id),
                            "path": str(r_res.remote_path or f"{dst_dir.rstrip('/')}/{file_name}"),
                            "rapid_uploaded": True,
                            "legacy_casx_converted": True,
                        }
                    )
                    break
                tried_details.append(f"{acc_name}({t_dtype}): {str(r_res.reason or '未命中秒传')[:200]}")
            except Exception as exc:
                logger.debug("legacy casx rapid materialize failed acc=%s drive=%s err=%s", acc.id, t_dtype, exc)
                tried_details.append(f"{acc_name}({t_dtype}): {str(exc).strip()[:200] or type(exc).__name__}")

        if not sources:
            detail_suffix = ("；详情：" + " | ".join(tried_details[:5])) if tried_details else ""
            return {
                "ok": False,
                "format": "legacy_casx_hash",
                "name": file_name,
                "size": file_size,
                "sha256": hashes.sha256,
                "owner_account": str(owner_acc.name) if owner_acc else "",
                "cloud_path": cloud_path,
                "tried_drives": tried_drives,
                "attempt_details": tried_details,
                "reason": (
                    f"旧版 CASX 哈希侧车（sha256={hashes.sha256[:12]}…）缺少 sources 清单，"
                    + (
                        f"已尝试秒传 {','.join(tried_drives)} 未命中{detail_suffix}"
                        if tried_drives
                        else "当前无支持对应哈希的已启用网盘"
                    )
                ),
            }

        manifest = build_cas_manifest(
            name=file_name,
            rel_path=norm_rel[:-4] if norm_rel.lower().endswith(".cas") else norm_rel,
            hashes=hashes,
            sources=sources,
        )
        manifest["legacy_casx_source"] = cloud_path
        if force_refresh:
            manifest["rematerialized_at"] = f"{_now_iso()}#{uuid.uuid4().hex[:8]}"
        try:
            existing_file, _ = _locate_local_cas_manifest_file(clean_path, cas_root_dir=cas_root_dir)
            local_file = existing_file or _safe_local_cas_path(eff_cas_root, norm_rel)
            _atomic_write_json_file(local_file, manifest)
        except OSError as exc:
            logger.warning("写入转换后的 CAS 清单失败 path=%s err=%s", norm_rel, exc)
        return {
            "ok": True,
            "format": "legacy_casx_converted",
            "manifest": manifest,
            "sources_count": len(sources),
        }


def _cas_source_identity(src: dict[str, Any]) -> tuple[str, int, str, str]:
    raw_d = str(src.get("drive") or src.get("drive_type") or "").strip().lower()
    dkey = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(raw_d, raw_d)
    aid = int(src.get("account_id") or 0)
    fid = str(src.get("fid") or "").strip()
    raw_p = str(src.get("path") or "").strip().strip("/")
    path = f"/{raw_p}" if raw_p else ""
    return (dkey, aid, fid, path)


def _source_matches_scope(
    src: dict[str, Any],
    *,
    allowed_drive_keys: set[str] | None,
    excluded_set: set[int],
) -> bool:
    dkey, aid, fid, path = _cas_source_identity(src)
    if not dkey or dkey not in dl2_redirect.DL2_DRIVE_SPECS:
        return False
    if allowed_drive_keys is not None and dkey not in allowed_drive_keys:
        return False
    if aid > 0 and aid in excluded_set:
        return False
    return bool(fid or path)


def _extract_file_hashes_from_manifest(manifest: dict[str, Any] | None) -> cas_rapid_upload.FileHashes | None:
    if not isinstance(manifest, dict):
        return None
    raw_hashes = manifest.get("hashes")
    if not isinstance(raw_hashes, dict):
        return None
    try:
        size = int(manifest.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return None
    hashes = cas_rapid_upload.FileHashes(
        size=size,
        md5=str(raw_hashes.get("md5") or "").strip().lower(),
        sha1=str(raw_hashes.get("sha1") or "").strip().lower(),
        sha256=str(raw_hashes.get("sha256") or "").strip().lower(),
        pre_sha1=str(raw_hashes.get("pre_sha1") or "").strip().lower(),
        pre_md5=str(raw_hashes.get("pre_md5") or "").strip().lower(),
        slice_md5=str(raw_hashes.get("slice_md5") or "").strip().lower(),
    )
    if not any(_hashes_cover_drive(hashes, dt) for dt in cas_rapid_upload.RAPID_UPLOAD_DRIVES):
        return None
    return hashes


def rematerialize_cas_manifest_sources(
    db: Any,
    clean_path: str,
    manifest: dict[str, Any],
    *,
    cas_root_dir: str = "",
    preferred_drive: str = "",
    allowed_drive_keys: set[str] | None = None,
    exclude_account_ids: Iterable[int] | None = None,
    failed_sources: list[dict[str, Any]] | None = None,
    session_bind: Any = None,
) -> dict[str, Any]:
    """当本地 `.cas` 清单指向的云端副本被删（Dl2PathNotFoundError）时，按清单内 hashes 按需重新秒传自愈并原子刷新本地清单。

    当 `db=None` 时，仅在查启用账号快照与缺 hashes 回退云端两处按需开启只读短会话，
    锁等待与 `attempt_rapid_upload` 网络 I/O 全程不占用 DB 连接池；传入 `db` 时保持 100% 向后兼容。
    """
    def _with_short_db(fn: Callable[[Any], Any]) -> Any:
        if db is not None:
            return fn(db)
        from app.db.session import session_scope

        with session_scope(bind=session_bind, auto_commit=False) as sdb:
            return fn(sdb)
    eff_cas_root = str(cas_root_dir or "cas").strip().strip("/") or "cas"
    lock_key = _strip_cas_root_prefix(clean_path, eff_cas_root) or str(clean_path or "").strip().strip("/")
    if lock_key.lower().endswith(".cas"):
        lock_key = lock_key[:-4]

    excluded_set = {int(x) for x in (exclude_account_ids or ()) if x is not None and int(x) > 0}
    norm_allowed = (
        {
            dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(str(x).strip().lower(), str(x).strip().lower())
            for x in allowed_drive_keys
            if str(x).strip()
        }
        if allowed_drive_keys is not None
        else None
    )
    norm_preferred = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(
        str(preferred_drive or "").strip().lower(),
        str(preferred_drive or "").strip().lower(),
    )
    failed_list = [s for s in (failed_sources or []) if isinstance(s, dict)]
    failed_ids = {_cas_source_identity(s) for s in failed_list}
    cd_key = _rematerialize_cooldown_key(lock_key, norm_allowed, excluded_set)

    with _acquire_legacy_cas_lock(lock_key):
        # 1) 锁内二次读取本地清单：若并发请求（如 HEAD + GET Range）已刷新出可用新 fid/source，直接复用，绝不重复秒传
        local_file, latest_manifest = _locate_local_cas_manifest_file(clean_path, cas_root_dir=cas_root_dir)
        if local_file is None:
            local_file, latest_manifest = _locate_local_cas_manifest_file(lock_key, cas_root_dir=eff_cas_root)

        if isinstance(latest_manifest, dict):
            latest_sources = [s for s in (latest_manifest.get("sources") or []) if isinstance(s, dict)]
            latest_remat_stamp = str(latest_manifest.get("rematerialized_at") or "").strip()
            caller_remat_stamp = str((manifest or {}).get("rematerialized_at") or "").strip()
            refreshed_sources = [
                s
                for s in latest_sources
                if _source_matches_scope(s, allowed_drive_keys=norm_allowed, excluded_set=excluded_set)
                and (_cas_source_identity(s) not in failed_ids or (latest_remat_stamp and latest_remat_stamp != caller_remat_stamp))
            ]
            # 若存在此前未失败的新 source，或并发请求刚更新了 rematerialized_at 戳，直接复用
            caller_ids = {_cas_source_identity(s) for s in ((manifest or {}).get("sources") or []) if isinstance(s, dict)}
            has_new_source = any(_cas_source_identity(s) not in caller_ids for s in refreshed_sources)
            if refreshed_sources and (has_new_source or (latest_remat_stamp and latest_remat_stamp != caller_remat_stamp)):
                return {
                    "ok": True,
                    "reused_from_concurrent": True,
                    "manifest": latest_manifest,
                    "new_sources": refreshed_sources,
                    "manifest_path": str(local_file) if local_file is not None else "",
                }

        # 2) 有界失败冷却：若近期该路径刚全盘秒传未命中，短路返回防播放器重试风暴
        in_cooldown, remain_sec, prev_reason = _check_rematerialize_cooldown(cd_key)
        if in_cooldown:
            return {
                "ok": False,
                "cooled_down": True,
                "cooldown_remaining_sec": round(remain_sec, 1),
                "reason": f"秒传自愈冷却中（剩余 {int(max(1.0, remain_sec))}s）：{prev_reason or '此前各网盘均未命中秒传'}",
            }

        base_manifest = dict(latest_manifest) if isinstance(latest_manifest, dict) else dict(manifest or {})
        hashes = _extract_file_hashes_from_manifest(base_manifest)

        # 3) 若清单缺少有效 hashes，回退强制重拉云端 .cas（force_refresh=True）
        if hashes is None:
            cloud_res = _with_short_db(
                lambda sdb: resolve_or_convert_legacy_cas_from_cloud(
                    sdb,
                    clean_path,
                    cas_root_dir=eff_cas_root,
                    preferred_drive=norm_preferred,
                    allow_rapid_materialize=True,
                    force_refresh=True,
                    allowed_drive_keys=norm_allowed,
                    exclude_account_ids=excluded_set,
                )
            )
            if cloud_res.get("ok") and isinstance(cloud_res.get("manifest"), dict):
                refreshed_m = cloud_res["manifest"]
                cand_sources = [
                    s
                    for s in (refreshed_m.get("sources") or [])
                    if isinstance(s, dict)
                    and _source_matches_scope(s, allowed_drive_keys=norm_allowed, excluded_set=excluded_set)
                ]
                if cand_sources:
                    _clear_rematerialize_cooldown_entry(cd_key)
                    return {
                        "ok": True,
                        "reused_from_concurrent": False,
                        "refreshed_from_cloud": True,
                        "manifest": refreshed_m,
                        "new_sources": cand_sources,
                    }
            reason = str(cloud_res.get("reason") or "本地清单缺少有效 hashes 且强制重拉云端 .cas 失败")
            _record_rematerialize_cooldown(cd_key, reason)
            return {"ok": False, "cooled_down": False, "reason": reason}

        # 4) 按现有优先级筛选支持该哈希的已启用网盘账号（短会话内快照出纯字段后立即归还连接，长网络 I/O 零 DB 占用）
        failed_account_ids = {int(s.get("account_id") or 0) for s in failed_list if int(s.get("account_id") or 0) > 0}
        failed_path_by_acc: dict[int, str] = {}
        failed_path_by_dtype: dict[str, str] = {}
        for s in failed_list:
            sp = str(s.get("path") or "").strip()
            if not sp:
                continue
            s_aid = int(s.get("account_id") or 0)
            s_dt = str(s.get("drive_type") or s.get("drive") or "").strip().lower()
            if s_aid > 0 and s_aid not in failed_path_by_acc:
                failed_path_by_acc[s_aid] = sp
            if s_dt and s_dt not in failed_path_by_dtype:
                failed_path_by_dtype[s_dt] = sp

        from app.extensions.runtime.adapter_registry import AdapterRegistry

        def _snapshot_candidate_accounts(sdb: Any) -> list[dict[str, Any]]:
            rows = (
                sdb.execute(
                    select(DriveAccount)
                    .where(DriveAccount.enabled.is_(True))
                    .order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
                )
                .scalars()
                .all()
            )
            metas: list[dict[str, Any]] = []
            for acc in rows:
                t_dtype = str(acc.drive_type or "").strip()
                if t_dtype not in cas_rapid_upload.RAPID_UPLOAD_DRIVES:
                    continue
                dkey = dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(t_dtype, t_dtype)
                if norm_allowed is not None and dkey not in norm_allowed:
                    continue
                aid = int(acc.id)
                if aid in excluded_set:
                    continue
                if not _hashes_cover_drive(hashes, t_dtype):
                    continue
                spec = dl2_redirect.DL2_DRIVE_SPECS.get(dkey)
                mode_rank = 0 if (spec and spec.mode == "redirect") else 1
                metas.append(
                    {
                        "id": aid,
                        "name": str(acc.name or ""),
                        "drive_type": t_dtype,
                        "drive_key": dkey,
                        "priority": int(getattr(acc, "priority", 0) or 0),
                        "mode_rank": mode_rank,
                        "config": AdapterRegistry.parse_config_json(t_dtype, acc.config_json, acc.cookie),
                    }
                )
            return metas

        candidates_meta: list[dict[str, Any]] = _with_short_db(_snapshot_candidate_accounts)

        candidates_meta.sort(
            key=lambda c: (
                c["mode_rank"],
                0 if c["drive_key"] == norm_preferred else 1,
                0 if c["id"] in failed_account_ids else 1,
                c["priority"],
                c["id"],
            )
        )

        if not candidates_meta:
            reason = "当前无满足哈希要求且允许使用的已启用网盘账号可供秒传自愈"
            _record_rematerialize_cooldown(cd_key, reason)
            return {"ok": False, "cooled_down": False, "reason": reason}

        raw_rel = str(base_manifest.get("rel_path") or lock_key or clean_path).strip().strip("/")
        if raw_rel.lower().endswith(".cas"):
            raw_rel = raw_rel[:-4]
        norm_rel = _strip_cas_root_prefix(raw_rel, eff_cas_root) or raw_rel
        file_name = str(base_manifest.get("name") or PurePosixPath(norm_rel).name or "media.mkv").strip()
        if file_name.lower().endswith(".cas"):
            file_name = file_name[:-4]
        rel_parent = str(PurePosixPath(norm_rel).parent).strip(".")
        is_legacy_casx = bool(
            base_manifest.get("legacy_casx_source")
            or any(
                isinstance(s, dict)
                and (s.get("legacy_casx_converted") or "/_legacy_casx/" in str(s.get("path") or ""))
                for s in (base_manifest.get("sources") or [])
            )
        )
        default_dir_parts = [eff_cas_root, "_legacy_casx", rel_parent.strip("/")] if is_legacy_casx else [eff_cas_root, rel_parent.strip("/")]
        default_dst_dir = "/" + "/".join(p for p in default_dir_parts if p)

        new_source: dict[str, Any] | None = None
        tried_details: list[str] = []
        for cand in candidates_meta:
            t_dtype = cand["drive_type"]
            t_name = cand["name"]
            aid = cand["id"]
            dkey = cand["drive_key"]
            prior_path = failed_path_by_acc.get(aid) or failed_path_by_dtype.get(t_dtype) or failed_path_by_dtype.get(dkey) or ""
            dst_dir = default_dst_dir
            if prior_path:
                norm_prior = "/" + prior_path.strip().strip("/")
                parent_str = str(PurePosixPath(norm_prior).parent)
                if parent_str and parent_str not in (".", "/"):
                    dst_dir = parent_str
            try:
                ad = AdapterFactory.create_adapter(t_dtype, config=cand["config"], account_name=t_name)
                if not getattr(ad, "is_active", False):
                    init_fn = getattr(ad, "init", None)
                    if callable(init_fn):
                        init_fn()
                r_res = cas_rapid_upload.attempt_rapid_upload(
                    ad,
                    t_dtype,
                    parent_path=dst_dir,
                    file_name=file_name,
                    hashes=hashes,
                    dedupe=False,
                )
                if r_res.matched and r_res.file_id:
                    new_path = str(r_res.remote_path or f"{dst_dir.rstrip('/')}/{file_name}")
                    new_source = {
                        "drive": dkey,
                        "drive_type": t_dtype,
                        "account_id": aid,
                        "account_name": t_name,
                        "fid": str(r_res.file_id),
                        "path": new_path,
                        "rapid_uploaded": True,
                        "rematerialized": True,
                    }
                    if is_legacy_casx:
                        new_source["legacy_casx_converted"] = True
                    break
                tried_details.append(f"{t_name}({t_dtype}): {str(r_res.reason or '未命中秒传')[:180]}")
            except Exception as exc:
                logger.warning("cas rematerialize rapid upload failed acc=%s drive=%s err=%s", aid, t_dtype, exc)
                tried_details.append(f"{t_name}({t_dtype}): {str(exc).strip()[:180] or type(exc).__name__}")
            finally:
                AdapterFactory.clear_cache(drive_type=t_dtype, account_name=t_name)

        if new_source is None:
            reason = "；".join(tried_details[:5]) or "所有可用网盘秒传均未命中"
            _record_rematerialize_cooldown(cd_key, reason)
            return {
                "ok": False,
                "cooled_down": False,
                "attempt_details": tried_details,
                "reason": reason,
            }

        # 5) 剔除本次确认 404 的失效 source（保留未尝试/被白名单排除的其他 source），写入新 fid/path 并原子覆写原本地清单路径
        existing_sources = [s for s in (base_manifest.get("sources") or []) if isinstance(s, dict)]
        kept_sources = [s for s in existing_sources if _cas_source_identity(s) not in failed_ids]
        new_sig = _cas_source_identity(new_source)
        merged_sources = [new_source] + [s for s in kept_sources if _cas_source_identity(s) != new_sig]

        updated_manifest = dict(base_manifest)
        updated_manifest["sources"] = merged_sources
        updated_manifest["updated_at"] = _now_iso()
        updated_manifest["rematerialized_at"] = f"{_now_iso()}#{uuid.uuid4().hex[:8]}"

        target_file = local_file if local_file is not None else _safe_local_cas_path(eff_cas_root, norm_rel)
        store_root = get_local_cas_store_dir(create=True).resolve()
        if not target_file.resolve().is_relative_to(store_root):
            target_file = _safe_local_cas_path(eff_cas_root, norm_rel)
        try:
            _atomic_write_json_file(target_file, updated_manifest)
        except OSError as exc:
            logger.warning("cas rematerialize atomic write manifest failed path=%s err=%s", target_file, exc)

        _clear_rematerialize_cooldown_entry(cd_key)
        logger.info(
            "cas rematerialize succeeded path=%s drive=%s acc=%s new_fid=%s manifest=%s",
            lock_key[:120],
            new_source["drive"],
            new_source["account_id"],
            new_source["fid"],
            target_file.name,
        )
        return {
            "ok": True,
            "reused_from_concurrent": False,
            "manifest": updated_manifest,
            "new_sources": [new_source],
            "manifest_path": str(target_file),
        }


def migrate_legacy_casx_files(
    db,
    *,
    dry_run: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    """扫描目录缓存中尚未被本地 cas_store 纳管的 `.cas` 文件，支持 Dry-Run 统计或批量转换生成标准播放清单。"""
    cfg = load_dl302_config(get_or_create_dl302_setting(db))
    cas_root_dir = str(cfg.get("cas_root_dir") or "").strip()
    eff_limit = max(1, min(200, int(limit or 50)))

    accounts = db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True))).scalars().all()
    acc_by_id: dict[int, DriveAccount] = {int(a.id): a for a in accounts}
    if not acc_by_id:
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "total_cas_in_cache": 0,
            "already_managed": 0,
            "unmanaged_count": 0,
            "processed": 0,
            "converted": 0,
            "failed": 0,
            "has_more": False,
            "remaining_count": 0,
            "sample_paths": [],
            "items": [],
            "message": "当前无已启用的网盘账号",
        }

    rows = (
        db.execute(
            select(DriveAccountLsdirCache)
            .where(
                DriveAccountLsdirCache.account_id.in_(list(acc_by_id.keys())),
                DriveAccountLsdirCache.is_dir.is_(False),
                DriveAccountLsdirCache.full_path.ilike("%.cas"),
            )
            .order_by(DriveAccountLsdirCache.full_path.asc())
        )
        .scalars()
        .all()
    )

    seen_paths: set[str] = set()
    already_managed = 0
    unmanaged_entries: list[tuple[str, str, int, str, str]] = []
    for row in rows:
        fp = str(row.full_path or "").strip().lstrip("/")
        if not fp:
            continue
        owner_acc = acc_by_id.get(int(row.account_id))
        stripped = _strip_account_media_prefix(owner_acc, fp) or fp
        rel_key = _strip_cas_root_prefix(stripped, cas_root_dir) or stripped
        if rel_key in seen_paths:
            continue
        seen_paths.add(rel_key)
        if has_playable_local_cas_manifest(rel_key, cas_root_dir=cas_root_dir) or (
            rel_key != fp and has_playable_local_cas_manifest(fp, cas_root_dir=cas_root_dir)
        ):
            already_managed += 1
        else:
            pref_drive = (
                dl2_redirect.DL2_DRIVE_TYPE_TO_KEY.get(str(owner_acc.drive_type or "").strip(), "")
                if owner_acc is not None
                else ""
            )
            unmanaged_entries.append((rel_key, pref_drive, int(row.account_id), str(row.fid or ""), "/" + fp))

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "total_cas_in_cache": len(seen_paths),
            "already_managed": already_managed,
            "unmanaged_count": len(unmanaged_entries),
            "converted": 0,
            "failed": 0,
            "has_more": len(unmanaged_entries) > eff_limit,
            "remaining_count": len(unmanaged_entries),
            "sample_paths": [entry[0] for entry in unmanaged_entries[:30]],
            "message": (
                f"[预览] 目录缓存中共发现 {len(seen_paths)} 个 .cas 文件："
                f"已纳管 {already_managed} 个，未转换/旧版 {len(unmanaged_entries)} 个"
            ),
        }

    converted = 0
    failed = 0
    items: list[dict[str, Any]] = []
    batch_adapter_cache: dict[int, Any] = {}
    batch_slice = unmanaged_entries[:eff_limit]
    for rel, pref_drive, acc_id, fid, full_path in batch_slice:
        res = resolve_or_convert_legacy_cas_from_cloud(
            db,
            rel,
            cas_root_dir=cas_root_dir,
            preferred_drive=pref_drive,
            allow_rapid_materialize=True,
            adapter_cache=batch_adapter_cache,
            known_account_id=acc_id,
            known_fid=fid,
            known_full_path=full_path,
        )
        if res.get("ok"):
            converted += 1
            items.append({"path": rel, "ok": True, "format": res.get("format"), "reason": ""})
        else:
            failed += 1
            items.append({"path": rel, "ok": False, "format": res.get("format"), "reason": str(res.get("reason") or "")})

    remaining_count = max(0, len(unmanaged_entries) - len(batch_slice))
    batch_ok = (converted > 0) or (failed == 0)
    batch_status = "success" if failed == 0 else ("partial" if converted > 0 else "failed")
    return {
        "ok": batch_ok,
        "status": batch_status,
        "dry_run": False,
        "total_cas_in_cache": len(seen_paths),
        "already_managed": already_managed,
        "unmanaged_count": len(unmanaged_entries),
        "processed": len(items),
        "converted": converted,
        "failed": failed,
        "has_more": remaining_count > 0,
        "remaining_count": remaining_count,
        "items": items[:50],
        "message": (
            f"旧版 CASX 迁移完成：处理 {len(items)} / {len(unmanaged_entries)} 个未纳管 .cas，"
            f"成功转换 {converted} 个，失败 {failed} 个"
            + (f"（剩余 {remaining_count} 个可再次执行）" if remaining_count > 0 else "")
        ),
    }
