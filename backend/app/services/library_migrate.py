"""F-152 入库搬迁（v2.27.0）：把已入库作品/单集从慢盘复制到快盘，并把播放链路切到目标盘的 302 旁路。

设计要点
--------
- 复用 dl302 的跨盘复制（`submit_copy_task`）：不自己搬字节、不重复实现哈希/断点；
- **提交即返回**（不阻塞 HTTP），进度靠 `get_copy_task` / `list_copy_task_items` 轮询；
- 完成钩子（幂等）：刷新目标盘 lsdir 缓存 -> 重建 .strm -> 把本次目录下的 .strm 前缀换成 /dl2/<drive>/ -> 刷 Emby；
- 状态落 `operation_logs`（module=library_migrate），`detail_json` 记 dl302 task_id 与钩子标记。
- 安全线：目标必须在目标账号同步根内；默认不覆盖（conflict 回报）；`delete_src` 只做软删且必须在复制成功之后。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import DetachedInstanceError

from app.core.errors import ApiError, bad_request
from app.core.settings import settings
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.operation_log import OperationLog
from app.services import cloud115_upload, cloud139_upload, cloud189_upload
from app.services.account_resolver import resolve_write_adapter
from app.services.account_write_coordinator import (
    acquire_account_write,
    mark_account_write_epoch,
    normalize_account_key,
)
from app.services.dl302_settings import extract_dl302_cache_base_paths
from app.services.dl302_strm import DRIVE_TYPE_ROUTE_MAP, iter_safe_strm_files, load_effective_strm_config, rebuild_dl302_strm
from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths
from app.services.library_delete import detect_scope, delete_work
from app.services.media_post import refresh as media_refresh
from app.thirdparty import dl302_grpc_client

logger = logging.getLogger(__name__)

MODULE = "library_migrate"
ACTION = "migrate"
DL2_DRIVE_SEGMENTS = {
    "cloud189": "189",
    "115": "115",
}
NATIVE_SUPPORTED_DST_DRIVES = ("cloud189", "115", "cloud139")
VALID_BACKENDS = {"native", "dl302"}
_NATIVE_LOCK = threading.Lock()
_NATIVE_CANCEL_EVENTS: dict[int, threading.Event] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parent(path: str) -> str:
    clean = "/" + str(path or "").strip("/")
    if clean.count("/") <= 1:
        return "/"
    return clean.rsplit("/", 1)[0]


def _clean(path: str) -> str:
    return "/" + str(path or "").strip("/")


def _snapshot_account(row: Any) -> SimpleNamespace:
    """D-45: 在 Session 关闭/commit 之前把 DriveAccount ORM 实例快照成纯内存对象，杜绝跨会话 DetachedInstanceError。"""
    return SimpleNamespace(
        id=int(getattr(row, "id", 0) or 0),
        name=str(getattr(row, "name", "") or ""),
        drive_type=str(getattr(row, "drive_type", "") or ""),
        cookie=str(getattr(row, "cookie", "") or ""),
        config_json=getattr(row, "config_json", None),
        is_default=bool(getattr(row, "is_default", False)),
        enabled=bool(getattr(row, "enabled", True)),
        runtime_status=str(getattr(row, "runtime_status", "") or ""),
    )


def _account(db: Session, name: str) -> DriveAccount:
    clean = str(name or "").strip()
    if not clean:
        raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", "请选择网盘账号")
    row = (
        db.execute(select(DriveAccount).where(DriveAccount.name == clean))
        .scalars()
        .first()
    )
    if row is None:
        raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", f"网盘账号不存在：{clean}")
    return row


def _extract_items(raw: Any) -> list[Any]:
    """不同适配器的 ls_dir 返回结构不一样（quark 是 `{"data": {"list": [...]}}`，有的直接给
    `{"items": [...]}` 或裸列表），这里统一取出条目列表。"""
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, dict):
        return []
    for key in ("items", "list", "file_list", "files"):
        value = raw.get(key)
        if isinstance(value, list):
            return value
    data = raw.get("data")
    if isinstance(data, dict):
        for key in ("items", "list", "file_list", "files"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _path_to_fid(adapter: Any, path: str) -> str:
    """把网盘路径换成 fid：夸克等驱动的 ls_dir 只认 fid，直接传路径会返回空列表。"""
    from app.services.monitor_organize import applier

    fid = applier.path_to_fid(adapter, path)
    return str(fid or "")


def _list_entries(adapter: Any, path: str) -> list[dict[str, Any]]:
    fid = _path_to_fid(adapter, path)
    try:
        raw = adapter.ls_dir(fid) if fid else adapter.ls_dir(path)
    except Exception as exc:  # 列目录失败要让调用方看见原因
        logger.warning("migrate 列目录失败 path=%s: %s", path, exc)
        raise
    items = _extract_items(raw)
    if not items and fid:
        # 少数驱动的 ls_dir 只认路径：用 fid 列空时退回路径再试一次
        try:
            fallback = adapter.ls_dir(path)
        except Exception as exc:
            logger.warning("migrate 列目录（按路径重试）失败 path=%s: %s", path, exc)
            fallback = None
        items = _extract_items(fallback)
    out: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("file_name") or item.get("name") or "").strip()
        if not name:
            continue
        is_dir = bool(item.get("dir")) or str(item.get("file_type", "")) == "0"
        out.append(
            {
                "name": name,
                "fid": str(item.get("fid") or ""),
                "is_dir": is_dir,
                "size": int(item.get("size") or 0),
            }
        )
    return out


def _collect(adapter: Any, work_path: str, *, max_depth: int = 4, max_files: int = 5000) -> tuple[list[dict[str, Any]], int]:
    """返回 (files, total_bytes)；files 里 rel 是相对 work_path 的路径。"""
    files: list[dict[str, Any]] = []
    total = 0

    def walk(path: str, prefix: str, depth: int) -> None:
        nonlocal total
        if depth > max_depth or len(files) >= max_files:
            return
        for entry in _list_entries(adapter, path):
            rel = f"{prefix}/{entry['name']}" if prefix else entry["name"]
            if entry["is_dir"]:
                walk(_clean(f"{path}/{entry['name']}"), rel, depth + 1)
            else:
                files.append({"rel": rel, "size": entry["size"], "fid": entry["fid"]})
                total += entry["size"]

    walk(_clean(work_path), "", 1)
    return files, total


def _walk_path_fid(adapter: Any, path: str) -> tuple[str | None, bool]:
    """D-1: 不依赖进程内路径缓存，逐级通过 ls_dir(fid) 实时定位目录 fid。

    返回 `(fid, verified_absent)`：
    - 找到目录返回 `(fid, False)`；
    - 确认某层父目录不存在（所有上级 ls_dir 均 code=0 成功但未命中）返回 `(None, True)`；
    - 上游报错/返回非 0 code 时抛 RuntimeError，由调用方按「无法确认 (None)」处理。
    """
    clean = _clean(path)
    if clean in ("", "/"):
        return "0", False
    segments = [seg for seg in clean.split("/") if seg]
    cur_fid = "0"
    for seg in segments:
        raw = adapter.ls_dir(cur_fid)
        if isinstance(raw, dict) and raw.get("code") not in (None, 0, "0"):
            raise RuntimeError(
                f"ls_dir 返回异常 code={raw.get('code')} msg={raw.get('message') or raw.get('msg') or ''}"
            )
        items = _extract_items(raw)
        matched = None
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("file_name") or item.get("name") or "").strip()
            if name == seg:
                matched = item
                break
        if matched is None:
            return None, True
        next_fid = str(matched.get("fid") or "").strip()
        if not next_fid:
            raise RuntimeError(f"目录项缺少 fid：{seg}")
        cur_fid = next_fid
    return cur_fid, False


def _dst_exists(adapter: Any, dst_path: str) -> bool | None:
    """D-1: 三态目标存在性检查：True=确存在，False=确不存在，None=无法确认（列举异常/失败，禁止当作不存在）。"""
    clean_dst = _clean(dst_path)
    if clean_dst in ("", "/"):
        return True
    parent = _parent(clean_dst)
    leaf = clean_dst.rsplit("/", 1)[-1]
    try:
        parent_fid, parent_absent = _walk_path_fid(adapter, parent)
        if parent_absent:
            return False
        if not parent_fid:
            return None
        raw = adapter.ls_dir(parent_fid)
        if isinstance(raw, dict) and raw.get("code") not in (None, 0, "0"):
            logger.warning(
                "migrate 检查目标存在性上游返回错误 path=%s fid=%s code=%s msg=%s",
                parent,
                parent_fid,
                raw.get("code"),
                raw.get("message") or raw.get("msg"),
            )
            return None
        items = _extract_items(raw)
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("file_name") or item.get("name") or "").strip()
            if name == leaf:
                return True
        return False
    except Exception as exc:
        logger.warning("migrate 检查目标存在性失败（判为无法确认 None）path=%s: %s", parent, exc)
        return None


def preflight(
    db: Session,
    *,
    work_path: str,
    src_account_name: str,
    dst_account_name: str,
    dst_path: str = "",
    conflict_policy: str = "skip",
) -> dict[str, Any]:
    work = _clean(work_path)
    scope = detect_scope(work)
    if scope == "episode":
        raise bad_request("MIGRATE_UNSUPPORTED_SCOPE", "入库搬迁当前只支持整部作品（目录）级别")
    target = _clean(dst_path) if str(dst_path or "").strip() else work
    if _clean(src_account_name) and _clean(src_account_name) == _clean(dst_account_name):
        if target == work:
            raise bad_request("MIGRATE_SAME_ACCOUNT", "源账号与目标账号相同时，必须指定不同的目标路径")
    src_adapter, src_name = resolve_write_adapter(db, src_account_name)
    dst_adapter, dst_name = resolve_write_adapter(db, dst_account_name)
    files, total = _collect(src_adapter, work)
    if not files:
        raise bad_request("MIGRATE_NO_FILES", f"源目录下没有可搬迁的文件：{work}")
    max_bytes = int(getattr(settings, "migrate_max_bytes", 50 * 1024**3) or 0)
    max_files = int(getattr(settings, "migrate_max_files", 200) or 0)
    if max_bytes and total > max_bytes:
        raise bad_request("MIGRATE_TOO_LARGE", f"本次搬迁 {total / 1024**3:.1f} GiB 超过上限 {max_bytes / 1024**3:.1f} GiB，请分批处理")
    if max_files and len(files) > max_files:
        raise bad_request("MIGRATE_TOO_MANY_FILES", f"本次搬迁 {len(files)} 个文件超过上限 {max_files}，请分批处理")
    exists = _dst_exists(dst_adapter, target)
    policy = str(conflict_policy or "skip").strip() or "skip"
    if exists is None:
        allowed = False
        reason: str | None = "无法确认目标路径是否存在（目标网盘目录查询异常），请稍后重试或检查目标账号登录状态"
    elif exists is True and policy != "overwrite":
        allowed = False
        reason = f"目标已存在同名内容，按当前 conflict_policy={policy} 跳过；如确需覆盖请改传 conflict_policy=overwrite"
    else:
        allowed = True
        reason = None
    return {
        "ok": True,
        "scope": scope,
        "src_account": src_name,
        "dst_account": dst_name,
        "src_path": work,
        "dst_path": target,
        "src_files": len(files),
        "src_bytes": total,
        "dst_exists": exists,
        "conflict_policy": policy,
        "sample": [f["rel"] for f in files[:5]],
        "estimate_seconds": int(total / (18 * 1024**2)) if total else 0,
        "allowed": allowed,
        "reason": reason,
    }


def _update_job(
    db: Session,
    log_id: int,
    *,
    status: str | None = None,
    summary: str | None = None,
    detail: dict[str, Any] | None = None,
    error: str | None = None,
    finished: bool = False,
) -> OperationLog:
    row = db.get(OperationLog, log_id)
    if row is None:
        raise bad_request("MIGRATE_JOB_NOT_FOUND", "搬迁任务不存在")
    if status:
        row.status = status
    if summary is not None:
        row.summary = summary
    if detail is not None:
        row.detail_json = json.dumps(detail, ensure_ascii=False)
    if error is not None:
        row.error_message = error[:2000]
    if finished:
        row.finished_at = _now()
        started = row.started_at
        if started is not None:
            base = started if started.tzinfo is None else started.replace(tzinfo=None)
            row.duration_ms = max(0, int((row.finished_at - base).total_seconds() * 1000))
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _job_detail(row: OperationLog) -> dict[str, Any]:
    try:
        data = json.loads(row.detail_json or "{}")
    except (TypeError, ValueError) as exc:
        logger.warning("migrate 任务 detail_json 解析失败 job=%s: %s", getattr(row, "id", None), exc)
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_backend(raw: str | None) -> str:
    default_val = str(getattr(settings, "migrate_default_backend", "native") or "native").strip().lower()
    val = str(raw or default_val or "native").strip().lower()
    if val not in VALID_BACKENDS:
        raise bad_request("MIGRATE_BACKEND_INVALID", f"不支持的搬迁后端：{val}（可选 native 或 dl302）")
    return val


def _build_source_dl_urls(src_row: DriveAccount, full_path: str) -> list[str]:
    """按账号 302_path 构造本机 `/dl/<drive>/...` 候选读取地址（优先相对路径，次选完整路径）。"""
    drive_type = str(getattr(src_row, "drive_type", "") or "").strip()
    route = DRIVE_TYPE_ROUTE_MAP.get(drive_type)
    if not route:
        return []
    base_url = str(getattr(settings, "migrate_dl_base_url", "http://127.0.0.1:8000") or "http://127.0.0.1:8000").rstrip("/")
    clean_full = _clean(full_path)
    candidates: list[str] = []
    for base in extract_dl302_cache_base_paths(src_row):
        clean_base = _clean(base)
        if clean_base != "/" and clean_full.startswith(clean_base + "/"):
            rel = clean_full[len(clean_base) :].lstrip("/")
            if rel:
                candidates.append(f"{base_url}{route}/{quote(rel, safe='/')}")
    full_rel = clean_full.lstrip("/")
    if full_rel:
        full_url = f"{base_url}{route}/{quote(full_rel, safe='/')}"
        if full_url not in candidates:
            candidates.append(full_url)
    return candidates


_STREAM_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _load_local_dl2_token() -> str:
    try:
        from app.db.session import SessionLocal
        from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

        with SessionLocal() as s:
            return str((load_dl302_config(get_or_create_dl302_setting(s)) or {}).get("dl2_url_token") or "").strip()
    except Exception as exc:
        logger.debug("migrate load local dl2_url_token skipped: %s", exc)
        return ""


def _resolve_adapter_direct_url(src_adapter: Any, fid: str) -> str:
    get_dl = getattr(src_adapter, "get_download_url_by_fid", None)
    if not callable(get_dl) or not fid:
        return ""
    try:
        sig = inspect.signature(get_dl)
        if "user_agent" in sig.parameters:
            return str(get_dl(fid, user_agent=_STREAM_USER_AGENT) or "").strip()
    except (TypeError, ValueError) as sig_exc:
        logger.debug("inspect get_download_url_by_fid signature skipped: %s", sig_exc)
    return str(get_dl(fid) or "").strip()


def _open_source_stream(
    src_row: Any,
    src_adapter: Any,
    *,
    full_path: str,
    fid: str,
) -> requests.Response:
    """打开源文件下载流：优先本机 `/dl/<drive>/`（零落盘），失败时回退适配器直链（统一 UA 兼容 115 绑定）。"""
    last_err = ""
    try:
        dl_urls = _build_source_dl_urls(src_row, full_path)
    except DetachedInstanceError as exc:
        raise ApiError(
            code="NATIVE_SOURCE_ROW_DETACHED",
            message="内部状态错误：账号对象已失效，请重试",
            http_status=500,
        ) from exc

    stream_headers = {"User-Agent": _STREAM_USER_AGENT}
    local_dl_headers = dict(stream_headers)
    dl2_token = _load_local_dl2_token()
    if dl2_token:
        local_dl_headers["X-DL2-Token"] = dl2_token
    req_hdr_kwargs: dict[str, Any] = {}
    local_hdr_kwargs: dict[str, Any] = {}
    try:
        get_sig = inspect.signature(requests.get)
        if "headers" in get_sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in get_sig.parameters.values()
        ):
            req_hdr_kwargs["headers"] = stream_headers
            local_hdr_kwargs["headers"] = local_dl_headers
    except (TypeError, ValueError) as sig_exc:
        logger.debug("inspect requests.get signature skipped: %s", sig_exc)
        req_hdr_kwargs["headers"] = stream_headers
        local_hdr_kwargs["headers"] = local_dl_headers

    for url in dl_urls:
        try:
            resp = requests.get(url, stream=True, timeout=(15, 180), **local_hdr_kwargs)
            if resp.status_code == 200:
                return resp
            last_err = f"HTTP {resp.status_code} ({url})"
            resp.close()
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            logger.warning("migrate 打开 /dl/ 源流失败 path=%s err=%s", full_path, last_err)

    direct_url = _resolve_adapter_direct_url(src_adapter, fid)
    if direct_url:
        resp = requests.get(direct_url, stream=True, timeout=(15, 180), **req_hdr_kwargs)
        if resp.status_code == 200:
            return resp
        last_err = f"adapter direct HTTP {resp.status_code}"
        resp.close()
    raise RuntimeError(f"无法读取源文件流 {full_path}：{last_err or '无可用下载通道'}")


def _read_source_range(
    src_row: Any,
    src_adapter: Any,
    *,
    full_path: str,
    fid: str,
    start: int,
    end: int,
) -> bytes:
    """按 HTTP Range 读取源文件指定字节区间（用于 115 initupload status=7 二次校验）。"""
    range_hdr = {"Range": f"bytes={int(start)}-{int(end)}", "User-Agent": _STREAM_USER_AGENT}
    local_range_hdr = dict(range_hdr)
    dl2_token = _load_local_dl2_token()
    if dl2_token:
        local_range_hdr["X-DL2-Token"] = dl2_token
    try:
        dl_urls = _build_source_dl_urls(src_row, full_path)
    except DetachedInstanceError as exc:
        raise ApiError(
            code="NATIVE_SOURCE_ROW_DETACHED",
            message="内部状态错误：账号对象已失效，请重试",
            http_status=500,
        ) from exc

    max_piece_bytes = max(1, int(end) - int(start) + 1)

    def _read_bounded(resp: requests.Response) -> bytes:
        chunks: list[bytes] = []
        read_len = 0
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            need = max_piece_bytes - read_len
            if need <= 0:
                break
            chunks.append(chunk[:need])
            read_len += min(len(chunk), need)
            if read_len >= max_piece_bytes:
                break
        return b"".join(chunks)

    for url in dl_urls:
        try:
            with requests.get(url, headers=local_range_hdr, stream=True, timeout=(15, 30)) as resp:
                if resp.status_code == 206 or (resp.status_code == 200 and int(start) == 0):
                    data = _read_bounded(resp)
                    if data:
                        return data
        except Exception as exc:
            logger.debug("migrate Range 读取 /dl/ 失败 path=%s err=%s", full_path, exc)
    direct_url = _resolve_adapter_direct_url(src_adapter, fid)
    if direct_url:
        with requests.get(direct_url, headers=range_hdr, stream=True, timeout=(15, 30)) as resp:
            if resp.status_code == 206 or (resp.status_code == 200 and int(start) == 0):
                data = _read_bounded(resp)
                if data:
                    return data
    return b""


def _ensure_dst_dir_fid(dst_adapter: Any, dir_path: str, cache: dict[str, str]) -> str:
    clean_dir = _clean(dir_path)
    if clean_dir in cache:
        return cache[clean_dir]
    res = dst_adapter.mkdir(clean_dir)
    if not isinstance(res, dict) or int(res.get("code", 1) or 0) != 0:
        msg = res.get("message") if isinstance(res, dict) else str(res)
        raise RuntimeError(f"创建目标目录失败 {clean_dir}：{msg}")
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    fid = str(data.get("fid") or "").strip()
    if not fid:
        raise RuntimeError(f"创建目标目录未返回 fid：{clean_dir}")
    cache[clean_dir] = fid
    return fid


def _ensure_cloud189_dir_fid(dst_adapter: Any, dir_path: str, cache: dict[str, str]) -> str:
    return _ensure_dst_dir_fid(dst_adapter, dir_path, cache)


def _run_native_migrate_job(
    job_id: int,
    *,
    files: list[dict[str, Any]],
    cancel_event: threading.Event,
) -> None:
    """后台执行 native 自研搬运（支持同账号快移 + 流式上传至天翼云盘 cloud189 / 115 网盘 + 完成钩子）。"""
    db = SessionLocal()
    try:
        row = db.get(OperationLog, job_id)
        if row is None:
            return
        detail = _job_detail(row)
        src_account = str(detail.get("src_account") or "")
        dst_account = str(detail.get("dst_account") or "")
        src_path = _clean(str(detail.get("src_path") or ""))
        dst_path = _clean(str(detail.get("dst_path") or ""))
        conflict_policy = str(detail.get("conflict_policy") or "skip")
        overwrite = conflict_policy == "overwrite"

        src_row = _snapshot_account(_account(db, src_account))
        dst_row = _snapshot_account(_account(db, dst_account))
        dst_drive_type = str(dst_row.drive_type or "").strip()
        same_account_move = int(src_row.id) == int(dst_row.id)
        src_account_key = normalize_account_key(src_row.name)
        dst_account_key = normalize_account_key(dst_row.name)
        src_adapter, _ = resolve_write_adapter(db, src_account)
        dst_adapter = src_adapter if same_account_move else resolve_write_adapter(db, dst_account)[0]
        db.commit()  # 释放读事务再进入长耗时流式搬运

        total_items = len(files)
        total_bytes = sum(int(f.get("size") or 0) for f in files)
        done_items = 0
        done_bytes_base = 0
        dir_fid_cache: dict[str, str] = {}
        last_flush_ts = time.monotonic()

        def _flush_progress(current_bytes: int, current_rel: str, *, force: bool = False) -> None:
            nonlocal last_flush_ts
            now = time.monotonic()
            if not force and (now - last_flush_ts) < 2.0:
                return
            last_flush_ts = now
            cur_total = done_bytes_base + current_bytes
            detail.update(
                {
                    "stage": "copying",
                    "total_items": total_items,
                    "done_items": done_items,
                    "failed_items": 0,
                    "total_bytes": total_bytes,
                    "done_bytes": cur_total,
                    "current_file": current_rel,
                    "progress": round(min(100.0, cur_total / total_bytes * 100), 1) if total_bytes else 0.0,
                }
            )
            _update_job(
                db,
                job_id,
                detail=detail,
                summary=f"自研搬运进行中（{done_items}/{total_items}）：{cur_total / 1024**3:.2f}/{total_bytes / 1024**3:.2f} GiB",
            )

        for item in files:
            if cancel_event.is_set():
                detail["stage"] = "cancelled"
                _update_job(db, job_id, status="cancelled", detail=detail, summary="入库搬迁已取消", finished=True)
                return

            rel = str(item.get("rel") or "").strip("/")
            size = int(item.get("size") or 0)
            fid = str(item.get("fid") or "")
            full_src = _clean(f"{src_path}/{rel}")
            full_dst = _clean(f"{dst_path}/{rel}")
            src_dir_item = _parent(full_src)
            dst_dir = _parent(full_dst)
            file_name = full_dst.rsplit("/", 1)[-1]

            # D-37: 同盘同账号内整理直接走高速 move_files + 落地核验（零流量），锁 [src_dir, dst_dir]
            if same_account_move:
                from app.services.monitor_organize import applier

                if not fid:
                    raise RuntimeError(f"同盘移动缺少源文件 fid：{full_src}")
                already_exists = False
                with acquire_account_write(
                    dst_account_key,
                    paths=[src_dir_item, dst_dir],
                    owner="library_migrate",
                    wait_seconds=60.0,
                ):
                    parent_fid = _ensure_dst_dir_fid(dst_adapter, dst_dir, dir_fid_cache)
                    if not overwrite:
                        try:
                            existing = _list_entries(dst_adapter, dst_dir)
                        except Exception as exc:
                            raise RuntimeError(f"检查目标目录存在性失败（为防误覆盖已中止）dir={dst_dir}：{exc}") from exc
                        if any((not e["is_dir"]) and e["name"] == file_name and (not size or e["size"] == size) for e in existing):
                            already_exists = True
                    if not already_exists:
                        mv_res = dst_adapter.move_files([fid], parent_fid)
                        if isinstance(mv_res, dict) and mv_res.get("code") not in (None, 0, "0"):
                            raise RuntimeError(f"同盘移动失败：{mv_res.get('message') or mv_res.get('code')}")
                        verified, verify_err = applier.verify_move_landed(
                            dst_adapter,
                            parent_fid,
                            moved_fid=fid,
                            expected_name=file_name,
                        )
                        if not verified:
                            raise RuntimeError(verify_err)
                done_items += 1
                done_bytes_base += size
                _flush_progress(0, rel, force=True)
                continue

            # 跨账号搬运：阶段 1 短锁目标目录执行 mkdir + 存在性核验
            already_exists = False
            with acquire_account_write(
                dst_account_key,
                paths=[dst_dir],
                owner="library_migrate",
                wait_seconds=60.0,
            ):
                parent_fid = _ensure_dst_dir_fid(dst_adapter, dst_dir, dir_fid_cache)
                if not overwrite:
                    try:
                        existing = _list_entries(dst_adapter, dst_dir)
                    except Exception as exc:
                        raise RuntimeError(f"检查目标目录存在性失败（为防误覆盖已中止）dir={dst_dir}：{exc}") from exc
                    if any((not e["is_dir"]) and e["name"] == file_name and (not size or e["size"] == size) for e in existing):
                        already_exists = True
            if already_exists:
                done_items += 1
                done_bytes_base += size
                _flush_progress(0, rel, force=True)
                continue

            # v2.32.0 / v2.37.0: 若 CAS 哈希缓存已命中该文件，短锁目标目录零流量尝试秒传；未命中再不持锁流式直传
            cached_hashes = None
            rapid_done = False
            try:
                from app.services import core_client

                cached_hashes = core_client.lookup_cas_cached_hashes(int(src_row.id), full_src, fid, size)
                if cached_hashes is not None:
                    with acquire_account_write(
                        dst_account_key,
                        paths=[dst_dir],
                        owner="library_migrate",
                        wait_seconds=60.0,
                    ):
                        if dst_drive_type == "cloud189":
                            r_res = cloud189_upload.rapid_upload_file(
                                dst_adapter,
                                parent_folder_id=parent_fid,
                                file_name=file_name,
                                file_size=cached_hashes.size or size,
                                file_md5=cached_hashes.md5,
                                slice_md5=cached_hashes.slice_md5,
                                overwrite=overwrite,
                            )
                        elif dst_drive_type == "115" and cached_hashes.sha1:
                            r_res = cloud115_upload.rapid_upload_file(
                                dst_adapter,
                                parent_folder_id=parent_fid,
                                file_name=file_name,
                                file_size=cached_hashes.size or size,
                                file_sha1=cached_hashes.sha1,
                                pre_sha1=cached_hashes.pre_sha1,
                                sign_range_reader=lambda s, e, _fp=full_src, _fid=fid: _read_source_range(
                                    src_row, src_adapter, full_path=_fp, fid=_fid, start=s, end=e
                                ),
                            )
                        elif dst_drive_type == "cloud139" and cached_hashes.sha256:
                            r_res = cloud139_upload.rapid_upload_file(
                                dst_adapter,
                                parent_folder_id=parent_fid,
                                file_name=file_name,
                                file_size=cached_hashes.size or size,
                                file_sha256=cached_hashes.sha256,
                                overwrite=overwrite,
                            )
                        else:
                            r_res = {"matched": False}
                    if r_res.get("matched"):
                        rapid_done = True
                        logger.info("migrate native 秒传命中，跳过流式传输 dst=%s file=%s size=%s", dst_drive_type, rel, size)
            except Exception as rapid_exc:
                logger.debug("migrate native 秒传探测失败，自动回退流式上传 dst=%s file=%s err=%s", dst_drive_type, rel, rapid_exc)

            if not rapid_done:
                def _on_progress(uploaded: int, _expected: int) -> None:
                    _flush_progress(uploaded, rel, force=False)

                if dst_drive_type == "115":
                    open_responses: list[requests.Response] = []

                    def _reopen_stream(_fp: str = full_src, _fid: str = fid):
                        r = _open_source_stream(src_row, src_adapter, full_path=_fp, fid=_fid)
                        open_responses.append(r)
                        return r.iter_content(chunk_size=1024 * 1024)

                    try:
                        # D-47: 延迟按需打开源流（stream=None），让 upload_stream 先做预检/已知 SHA1 init_upload，失败不白下源流
                        cloud115_upload.upload_stream(
                            dst_adapter,
                            parent_folder_id=parent_fid,
                            file_name=file_name,
                            file_size=int(size or 0),
                            stream=None,
                            file_sha1=str(getattr(cached_hashes, "sha1", "") or ""),
                            pre_sha1=str(getattr(cached_hashes, "pre_sha1", "") or ""),
                            sign_range_reader=lambda s, e, _fp=full_src, _fid=fid: _read_source_range(
                                src_row, src_adapter, full_path=_fp, fid=_fid, start=s, end=e
                            ),
                            stream_reopener=_reopen_stream,
                            cancel_event=cancel_event,
                            progress_cb=_on_progress,
                        )
                    finally:
                        for r in open_responses:
                            try:
                                r.close()
                            except Exception as close_exc:
                                logger.debug("migrate close 115 source stream failed: %s", close_exc)
                elif dst_drive_type == "cloud139":
                    open_responses_139: list[requests.Response] = []

                    def _reopen_stream_139(_fp: str = full_src, _fid: str = fid):
                        r = _open_source_stream(src_row, src_adapter, full_path=_fp, fid=_fid)
                        open_responses_139.append(r)
                        return r.iter_content(chunk_size=1024 * 1024)

                    try:
                        cloud139_upload.upload_stream(
                            dst_adapter,
                            parent_folder_id=parent_fid,
                            file_name=file_name,
                            file_size=int(size or 0),
                            stream=None,
                            file_sha256=str(getattr(cached_hashes, "sha256", "") or ""),
                            stream_reopener=_reopen_stream_139,
                            overwrite=overwrite,
                            cancel_event=cancel_event,
                            progress_cb=_on_progress,
                        )
                    finally:
                        for r in open_responses_139:
                            try:
                                r.close()
                            except Exception as close_exc:
                                logger.debug("migrate close 139 source stream failed: %s", close_exc)
                else:
                    resp = _open_source_stream(src_row, src_adapter, full_path=full_src, fid=fid)
                    try:
                        content_len = int(resp.headers.get("Content-Length") or size or 0)
                        upload_size = content_len or size
                        cloud189_upload.upload_stream(
                            dst_adapter,
                            parent_folder_id=parent_fid,
                            file_name=file_name,
                            file_size=upload_size,
                            stream=resp.iter_content(chunk_size=1024 * 1024),
                            overwrite=overwrite,
                            cancel_event=cancel_event,
                            progress_cb=_on_progress,
                        )
                    finally:
                        resp.close()

            if not rapid_done:
                mark_account_write_epoch(dst_account_key, paths=[dst_dir])
            done_items += 1
            done_bytes_base += size
            _flush_progress(0, rel, force=True)

        if cancel_event.is_set():
            detail["stage"] = "cancelled"
            _update_job(db, job_id, status="cancelled", detail=detail, summary="入库搬迁已取消", finished=True)
            return

        mark_account_write_epoch(dst_account_key, paths=[dst_path])
        if same_account_move:
            mark_account_write_epoch(src_account_key, paths=[src_path])

        detail.update(
            {
                "stage": "hooks",
                "done_items": done_items,
                "done_bytes": done_bytes_base,
                "progress": 100.0,
            }
        )
        if not bool(detail.get("hooks_done")):
            hooks = _run_hooks(db, job_id=job_id, detail=detail)
            detail["hooks"] = hooks
            detail["hooks_done"] = True
        detail["stage"] = "done"
        summary = f"自研搬运完成：{done_items}/{total_items} 个文件，{done_bytes_base / 1024**3:.2f} GiB"
        _update_job(db, job_id, status="success", detail=detail, summary=summary, finished=True)
    except (
        cloud189_upload.Cloud189UploadCancelled,
        cloud115_upload.Cloud115UploadCancelled,
        cloud139_upload.Cloud139UploadCancelled,
    ):
        row = db.get(OperationLog, job_id)
        if row is not None and str(row.status or "") != "cancelled":
            detail = _job_detail(row)
            detail["stage"] = "cancelled"
            _update_job(db, job_id, status="cancelled", detail=detail, summary="入库搬迁已取消", finished=True)
    except Exception as exc:
        logger.warning("migrate native 执行失败 job=%s: %s", job_id, exc)
        row = db.get(OperationLog, job_id)
        if row is not None:
            detail = _job_detail(row)
            detail["stage"] = "failed"
            detail["failed_items"] = max(1, int(detail.get("failed_items") or 0))
            _update_job(
                db,
                job_id,
                status="failed",
                detail=detail,
                summary=f"自研搬运失败：{str(exc)[:180]}",
                error=str(exc)[:1000],
                finished=True,
            )
    finally:
        with _NATIVE_LOCK:
            _NATIVE_CANCEL_EVENTS.pop(job_id, None)
        db.close()


def submit(
    db: Session,
    *,
    work_path: str,
    src_account_name: str,
    dst_account_name: str,
    dst_path: str = "",
    switch_strm: bool = True,
    delete_src: bool = False,
    conflict_policy: str = "skip",
    transfer_backend: str | None = None,
    dry_run: bool = True,
    actor: str = "",
) -> dict[str, Any]:
    backend = _normalize_backend(transfer_backend)
    preview = preflight(
        db,
        work_path=work_path,
        src_account_name=src_account_name,
        dst_account_name=dst_account_name,
        dst_path=dst_path,
        conflict_policy=conflict_policy,
    )
    preview["transfer_backend"] = backend
    if dry_run:
        preview["dry_run"] = True
        return preview
    if not preview["allowed"]:
        if preview.get("dst_exists") is None:
            raise bad_request(
                "MIGRATE_SUBMIT_FAILED",
                str(preview.get("reason") or f"目标路径状态查询失败，已中止搬迁以防误覆盖：{preview['dst_path']}"),
            )
        raise bad_request("MIGRATE_DST_EXISTS", f"目标已存在：{preview['dst_path']}（如需覆盖请显式选择 overwrite）")

    src_row = _account(db, preview["src_account"])
    dst_row = _account(db, preview["dst_account"])
    dst_drive_type = str(getattr(dst_row, "drive_type", "") or "").strip()
    same_account_move = int(src_row.id) == int(dst_row.id)
    if backend == "dl302":
        raise bad_request(
            "MIGRATE_BACKEND_UNAVAILABLE",
            "内置 Go dl302 已于 v2.33.0 彻底移除，跨盘搬运请改用 transfer_backend=native（支持目标：天翼云盘 cloud189、115 网盘，以及同账号内快速整理）",
        )
    if backend == "native":
        from app.extensions.adapters.adapter_factory import AdapterFactory

        same_account_can_move = same_account_move and AdapterFactory.supports_move(dst_drive_type)
        if dst_drive_type not in NATIVE_SUPPORTED_DST_DRIVES and not same_account_can_move:
            raise bad_request(
                "MIGRATE_BACKEND_UNSUPPORTED",
                f"native 自研跨盘搬运当前支持目标为天翼云盘（cloud189）、115 网盘（115）、移动 139（cloud139）或同账号内整理，当前目标为 {dst_drive_type or '未知'}",
            )

    files_for_native: list[dict[str, Any]] = []
    if backend == "native":
        src_adapter, _ = resolve_write_adapter(db, preview["src_account"])
        files_for_native, _ = _collect(src_adapter, preview["src_path"])

    detail = {
        "stage": "submitting",
        "scope": preview["scope"],
        "transfer_backend": backend,
        "src_account": preview["src_account"],
        "dst_account": preview["dst_account"],
        "src_path": preview["src_path"],
        "dst_path": preview["dst_path"],
        "src_files": preview["src_files"],
        "src_bytes": preview["src_bytes"],
        "total_items": preview["src_files"],
        "done_items": 0,
        "failed_items": 0,
        "total_bytes": preview["src_bytes"],
        "done_bytes": 0,
        "progress": 0.0,
        "switch_strm": bool(switch_strm),
        "delete_src": bool(delete_src),
        "conflict_policy": str(conflict_policy or "skip"),
        "actor": str(actor or ""),
        "hooks_done": False,
        "dl302_task_id": "",
    }
    row = OperationLog(
        module=MODULE,
        action=ACTION,
        target_type="library_work",
        target_id=preview["src_path"],
        target_name=preview["src_path"].rsplit("/", 1)[-1],
        trigger="manual",
        status="running",
        summary=f"入库搬迁[{backend}] {preview['src_path']} -> {preview['dst_account']}（{preview['src_files']} 个文件 / {preview['src_bytes'] / 1024**3:.2f} GiB）",
        detail_json=json.dumps(detail, ensure_ascii=False),
        started_at=_now(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    job_id = int(row.id)

    db.commit()  # 提交事务后再发 RPC / 启后台线程（R2-65 教训：长任务不占写锁）

    if backend == "native":
        cancel_event = threading.Event()
        with _NATIVE_LOCK:
            _NATIVE_CANCEL_EVENTS[job_id] = cancel_event
        detail["stage"] = "copying"
        _update_job(db, job_id, detail=detail)

        def _on_queued_cancel() -> None:
            with _NATIVE_LOCK:
                _NATIVE_CANCEL_EVENTS.pop(job_id, None)
            try:
                with SessionLocal() as cancel_db:
                    row = cancel_db.get(OperationLog, job_id)
                    if row is not None and str(row.status or "") not in {"success", "failed", "cancelled"}:
                        det = _job_detail(row)
                        det["stage"] = "cancelled"
                        _update_job(
                            cancel_db,
                            job_id,
                            status="cancelled",
                            detail=det,
                            summary="入库搬迁在排队阶段已取消",
                            finished=True,
                        )
            except Exception as exc:
                logger.debug("library_migrate on_cancel cleanup failed job=%s err=%s", job_id, exc)

        try:
            from app.services.background_jobs import background_job_manager

            background_job_manager.submit(
                "library_migrate",
                lambda _ctx: _run_native_migrate_job(job_id, files=files_for_native, cancel_event=cancel_event),
                name=f"库内搬迁 #{job_id}",
                dedup_key=f"migrate:{job_id}",
                max_concurrency=2,
                job_id=f"migrate_{job_id}",
                cancel_event=cancel_event,
                on_cancel=_on_queued_cancel,
            )
        except Exception:
            with _NATIVE_LOCK:
                _NATIVE_CANCEL_EVENTS.pop(job_id, None)
            raise
        return {
            "ok": True,
            "job_id": job_id,
            "dry_run": False,
            "transfer_backend": "native",
            **{k: detail[k] for k in ("src_path", "dst_path", "src_files", "src_bytes", "dl302_task_id")},
        }

    try:
        resp = dl302_grpc_client.submit_copy_task(
            src_drive_type=str(getattr(src_row, "drive_type", "") or ""),
            src_account=preview["src_account"],
            src_path=preview["src_path"],
            dst_drive_type=dst_drive_type,
            dst_account=preview["dst_account"],
            dst_path=preview["dst_path"],
            conflict_policy=detail["conflict_policy"],
            concurrency=4,
            auto_wash=False,
        )
    except Exception as exc:
        logger.warning("migrate 提交跨盘复制失败 job=%s: %s", job_id, exc)
        _update_job(db, job_id, status="failed", summary="入库搬迁提交失败", error=str(exc)[:500], finished=True)
        raise bad_request("MIGRATE_SUBMIT_FAILED", f"提交跨盘复制失败：{exc}")

    task_id = ""
    for attr in ("task_id", "taskId", "id"):
        value = getattr(resp, attr, "")
        if str(value or "").strip():
            task_id = str(value).strip()
            break
    if not task_id:
        task = getattr(resp, "task", None)
        task_id = str(getattr(task, "task_id", "") or getattr(task, "id", "") or "").strip()
    detail.update({"stage": "copying", "dl302_task_id": task_id})
    _update_job(db, job_id, detail=detail)
    return {
        "ok": True,
        "job_id": job_id,
        "dry_run": False,
        "transfer_backend": "dl302",
        **{k: detail[k] for k in ("src_path", "dst_path", "src_files", "src_bytes", "dl302_task_id")},
    }


def _rewrite_dl2_prefix(
    db: Session,
    *,
    rel_dir: str,
    drive_type: str,
    dst_account: str = "",
    src_drive_type: str = "",
) -> dict[str, Any]:
    segment = DL2_DRIVE_SEGMENTS.get(str(drive_type or ""))
    if not segment or not bool(getattr(settings, "dl2_enabled", True)):
        return {"ok": False, "skipped": True, "reason": "dl2 未启用或不支持的驱动"}
    config = load_effective_strm_config(db)
    root = Path(str(config.get("strm_root_dir") or "/strm").strip() or "/strm")
    clean_rel = str(rel_dir or "").strip("/")
    candidate_dirs: list[Path] = []
    if clean_rel:
        candidate_dirs.append(root / clean_rel)
    if dst_account and db is not None:
        try:
            dst_row = _account(db, dst_account)
            for base in extract_dl302_cache_base_paths(dst_row):
                cb = str(base or "").strip("/")
                if cb and clean_rel.startswith(cb + "/"):
                    stripped = clean_rel[len(cb) + 1 :]
                    candidate_dirs.append(root / stripped)
                    candidate_dirs.append(root / dst_account / stripped)
            candidate_dirs.append(root / dst_account / clean_rel)
        except Exception as exc:
            logger.debug("migrate 计算 dl2 候选目录跳过 account=%s: %s", dst_account, exc)

    dedup_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for d in candidate_dirs:
        key = str(d)
        if key not in seen_dirs:
            seen_dirs.add(key)
            dedup_dirs.append(d)

    old_prefixes = [f"/dl/{segment}/"]
    src_seg_map = {"115": "115", "cloud139": "139", "cloud189": "189", "quark": "quark", "uc": "uc", "guangya": "guangya"}
    src_seg = src_seg_map.get(str(src_drive_type or "").strip())
    if src_seg and f"/dl/{src_seg}/" not in old_prefixes:
        old_prefixes.append(f"/dl/{src_seg}/")
    new = f"/dl2/{segment}/"
    changed = 0
    scanned = 0
    matched_roots: list[str] = []
    for target in dedup_dirs:
        if not target.exists():
            continue
        matched_roots.append(str(target))
        for fpath, _rel in iter_safe_strm_files(target):
            scanned += 1
            try:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                logger.warning("migrate 读取 .strm 失败 %s: %s", fpath, exc)
                continue
            updated = text
            for old in old_prefixes:
                if old in updated:
                    updated = updated.replace(old, new)
            if updated == text:
                continue
            fpath.write_text(updated, encoding="utf-8")
            changed += 1
    return {
        "ok": True,
        "scanned": scanned,
        "changed": changed,
        "root": matched_roots[0] if matched_roots else str(root / clean_rel),
    }


def _refresh_emby(db: Session) -> list[dict[str, Any]]:
    """复用 library_delete 的写法：逐个启用的外部媒体库触发刷新。"""
    results: list[dict[str, Any]] = []
    targets = db.execute(
        select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))
    ).scalars().all()
    for target in targets:
        try:
            outcome = media_refresh.refresh_target(db, target, trigger="library_migrate")
        except Exception as exc:  # 外部库异常不影响搬迁结果
            logger.warning("migrate 刷新外部媒体库失败 target=%s err=%s", getattr(target, "id", None), exc)
            outcome = {"ok": False, "message": str(exc)}
        results.append(
            {
                "target_id": int(getattr(target, "id", 0) or 0),
                "name": str(getattr(target, "name", "") or ""),
                "ok": bool(outcome.get("ok")),
            }
        )
    return results


def _run_hooks(db: Session, *, job_id: int, detail: dict[str, Any]) -> dict[str, Any]:
    hooks: dict[str, Any] = {}
    dst_account = str(detail.get("dst_account") or "")
    src_account = str(detail.get("src_account") or "")
    dst_path = str(detail.get("dst_path") or "")
    try:
        dst_row = _account(db, dst_account)
        stats = refresh_drive_account_lsdir_paths(
            int(dst_row.id),
            savepath=dst_path,
            relative_dir_paths=[],
            source="library_migrate",
            recursive_savepath=True,
            wait_if_busy=True,
            max_wait_seconds=60.0,
            trigger_strm=False,
        )
        hooks["lsdir"] = {"ok": True, "scanned_dirs": int(getattr(stats, "scanned_dirs", 0) or 0)}
        from app.services.cache_freshness_coordinator import notify_mutation

        notify_mutation(
            dst_row,
            [dst_path or "/"],
            write_through_done=True,
            invalidate_adapter_cache=True,
            source="library_migrate:dst",
        )
    except Exception as exc:
        logger.warning("migrate 刷新 lsdir 失败 job=%s: %s", job_id, exc)
        hooks["lsdir"] = {"ok": False, "error": str(exc)[:200]}
    if bool(detail.get("switch_strm")):
        try:
            # P1-1 (B-02): 外部独立会话刷完 lsdir 缓存后刷新事务快照，避免 MySQL 读旧缓存
            db.rollback()
            db.expire_all()
            strm = rebuild_dl302_strm(db, trigger="library_migrate")
            hooks["strm"] = {"ok": bool(strm.get("ok", True)), "added": strm.get("added_files"), "total": strm.get("total_files")}
        except Exception as exc:
            logger.warning("migrate 重建 STRM 失败 job=%s: %s", job_id, exc)
            hooks["strm"] = {"ok": False, "error": str(exc)[:200]}
        try:
            dst_row = _account(db, dst_account)
            src_drive_type = ""
            if src_account:
                try:
                    src_drive_type = str(getattr(_account(db, src_account), "drive_type", "") or "")
                except Exception as exc_src:
                    logger.debug("migrate 读取源账号类型跳过 account=%s: %s", src_account, exc_src)
            hooks["dl2"] = _rewrite_dl2_prefix(
                db,
                rel_dir=dst_path,
                drive_type=str(getattr(dst_row, "drive_type", "") or ""),
                dst_account=dst_account,
                src_drive_type=src_drive_type,
            )
        except Exception as exc:
            logger.warning("migrate 切换 dl2 前缀失败 job=%s: %s", job_id, exc)
            hooks["dl2"] = {"ok": False, "error": str(exc)[:200]}
        hooks["emby"] = _refresh_emby(db)
    else:
        # D-22: switch_strm=false 时绝不触发全量 STRM 重建或刷库，避免为测试/隔离目录生成死链 .strm
        hooks["strm"] = {"ok": True, "skipped": True, "reason": "switch_strm=false"}
        hooks["emby"] = []
    if bool(detail.get("delete_src")):
        src_acc_name = str(detail.get("src_account") or "")
        src_del_path = str(detail.get("src_path") or "")
        src_acc_key = normalize_account_key(src_acc_name)
        try:
            with acquire_account_write(
                src_acc_key,
                paths=[src_del_path or "/"],
                owner="library_migrate",
                wait_seconds=60.0,
            ):
                hooks["delete_src"] = delete_work(
                    db,
                    work_path=src_del_path,
                    account_name=src_acc_name,
                    dry_run=False,
                    permanent=False,
                    refresh_emby=False,
                    deleted_by=str(detail.get("actor") or "library_migrate"),
                    trigger="library_migrate",
                )
            mark_account_write_epoch(src_acc_key, paths=[src_del_path or "/"])
            try:
                src_row = _account(db, src_acc_name)
                from app.services.cache_freshness_coordinator import notify_mutation

                notify_mutation(
                    src_row,
                    [src_del_path or "/"],
                    write_through_done=False,
                    invalidate_adapter_cache=True,
                    source="library_migrate:delete_src",
                )
            except Exception as coord_exc:
                logger.debug("migrate 删源后通知缓存协调器跳过 account=%s err=%s", src_acc_name, coord_exc)
        except Exception as exc:
            logger.warning("migrate 删除源失败 job=%s: %s", job_id, exc)
            hooks["delete_src"] = {"ok": False, "error": str(exc)[:200]}
    return hooks


def refresh_job(db: Session, job_id: int, *, run_hooks: bool = True) -> dict[str, Any]:
    row = db.get(OperationLog, job_id)
    if row is None:
        raise bad_request("MIGRATE_JOB_NOT_FOUND", "搬迁任务不存在")
    detail = _job_detail(row)
    task_id = str(detail.get("dl302_task_id") or "")
    if not task_id:
        return {"ok": True, "job_id": job_id, "status": row.status, "detail": detail}
    if str(row.status or "") in {"success", "failed", "cancelled"}:
        return {"ok": True, "job_id": job_id, "status": row.status, "detail": detail}
    try:
        resp = dl302_grpc_client.get_copy_task(task_id=task_id)
    except Exception as exc:
        logger.warning("migrate 查询复制进度失败 job=%s: %s", job_id, exc)
        return {"ok": False, "job_id": job_id, "status": row.status, "detail": detail, "error": str(exc)[:200]}
    status = str(getattr(resp, "status", "") or "").lower()
    total_items = int(getattr(resp, "total_items", 0) or 0)
    done_items = int(getattr(resp, "done_items", 0) or 0)
    failed_items = int(getattr(resp, "failed_items", 0) or 0)
    total_bytes = int(getattr(resp, "total_bytes", 0) or 0)
    done_bytes = int(getattr(resp, "done_bytes", 0) or 0)
    last_error = str(getattr(resp, "last_error", "") or "")
    detail.update(
        {
            "dl302_status": status,
            "total_items": total_items,
            "done_items": done_items,
            "failed_items": failed_items,
            "total_bytes": total_bytes,
            "done_bytes": done_bytes,
            "progress": round(done_bytes / total_bytes * 100, 1) if total_bytes else 0.0,
        }
    )
    if status in {"failed", "canceled", "cancelled"} or failed_items:
        detail["stage"] = "failed"
        _update_job(
            db,
            job_id,
            status="failed",
            detail=detail,
            summary=f"入库搬迁失败：{done_items}/{total_items} 完成，{failed_items} 失败",
            error=last_error[:500] or "跨盘复制失败",
            finished=True,
        )
        return {"ok": True, "job_id": job_id, "status": "failed", "detail": detail}
    if status in {"success", "done", "finished"} or (total_items and done_items >= total_items):
        if bool(detail.get("switch_strm")) and not bool(detail.get("hooks_done")):
            hooks = _run_hooks(db, job_id=job_id, detail=detail)
            detail["hooks"] = hooks
            detail["hooks_done"] = True
            detail["stage"] = "done"
        summary = f"入库搬迁完成：{done_items}/{total_items} 个文件，{done_bytes / 1024**3:.2f} GiB"
        _update_job(db, job_id, status="success", detail=detail, summary=summary, finished=True)
        return {"ok": True, "job_id": job_id, "status": "success", "detail": detail}
    detail["stage"] = "copying"
    _update_job(db, job_id, detail=detail, summary=f"入库搬迁进行中：{done_bytes / 1024**3:.2f}/{total_bytes / 1024**3:.2f} GiB")
    return {"ok": True, "job_id": job_id, "status": "running", "detail": detail}


def cancel_job(db: Session, job_id: int) -> dict[str, Any]:
    row = db.get(OperationLog, job_id)
    if row is None:
        raise bad_request("MIGRATE_JOB_NOT_FOUND", "搬迁任务不存在")
    detail = _job_detail(row)
    with _NATIVE_LOCK:
        ev = _NATIVE_CANCEL_EVENTS.get(int(job_id))
        if ev is not None:
            ev.set()
    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.cancel("library_migrate", f"migrate_{int(job_id)}", message="入库搬迁已取消")
    except Exception as exc:
        logger.debug("cancel library_migrate in background_job_manager ignored job=%s err=%s", job_id, exc)
    task_id = str(detail.get("dl302_task_id") or "")
    if task_id:
        try:
            dl302_grpc_client.cancel_copy_task(task_id=task_id)
        except Exception as exc:
            logger.warning("migrate 取消跨盘复制失败 job=%s: %s", job_id, exc)
            detail["cancel_error"] = str(exc)[:200]
    detail["stage"] = "cancelled"
    _update_job(db, job_id, status="cancelled", detail=detail, summary="入库搬迁已取消", finished=True)
    return {"ok": True, "job_id": job_id, "status": "cancelled"}


def list_jobs(db: Session, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = (
        db.execute(
            select(OperationLog)
            .where(OperationLog.module == MODULE, OperationLog.action == ACTION)
            .order_by(OperationLog.id.desc())
            .limit(max(1, min(int(limit or 20), 100)))
        )
        .scalars()
        .all()
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        detail = _job_detail(row)
        st = str(row.status or "")
        total_bytes = int(detail.get("total_bytes") or detail.get("src_bytes") or 0)
        done_bytes = int(detail.get("done_bytes") or 0)
        total_items = int(detail.get("total_items") or detail.get("src_files") or 0)
        done_items = int(detail.get("done_items") or 0)
        if st == "success":
            if total_bytes > 0 and done_bytes <= 0:
                done_bytes = total_bytes
            if total_items > 0 and done_items <= 0:
                done_items = total_items
        raw_progress = detail.get("progress")
        if raw_progress is not None:
            progress = float(raw_progress)
        elif st == "success":
            progress = 100.0
        elif total_bytes > 0:
            progress = round(min(100.0, done_bytes / total_bytes * 100.0), 1)
        else:
            progress = 0.0
        out.append(
            {
                "job_id": int(row.id),
                "status": st,
                "summary": str(row.summary or ""),
                "error": str(row.error_message or ""),
                "transfer_backend": detail.get("transfer_backend", "dl302"),
                "src_account": detail.get("src_account", ""),
                "src_path": detail.get("src_path", ""),
                "dst_account": detail.get("dst_account", ""),
                "dst_path": detail.get("dst_path", ""),
                "switch_strm": bool(detail.get("switch_strm", True)),
                "progress": progress,
                "done_items": done_items,
                "total_items": total_items,
                "done_bytes": done_bytes,
                "total_bytes": total_bytes,
                "current_file": str(detail.get("current_file") or ""),
                "stage": detail.get("stage", ""),
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            }
        )
    return out


__all__ = ["preflight", "submit", "refresh_job", "cancel_job", "list_jobs"]
