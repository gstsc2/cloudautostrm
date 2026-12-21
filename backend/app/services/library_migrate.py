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
from typing import Any, Iterator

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
from app.services.dl302_strm import iter_safe_strm_files, load_effective_strm_config, rebuild_dl302_strm
from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths
from app.services.library_delete import detect_scope
from app.services.media_post import refresh as media_refresh
from app.services.transfer_pipeline_common import verify_copy_size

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


def verify_native_upload(
    adapter: Any, directory: str, name: str, expected_size: int, result: dict[str, Any] | None, *, delete_source: bool,
) -> str | None:
    """上传回执可能只回显请求大小。删源前必须从目标盘重新读取实际文件。"""
    if expected_size <= 0:
        return
    receipt = result or {}
    verify_copy_size(expected_size, receipt.get("size", receipt.get("file_size")))
    if delete_source:
        matches = [e for e in _list_entries(adapter, directory) if not e["is_dir"] and e["name"] == name]
        actual = matches[0]["size"] if len(matches) == 1 else None
        verify_copy_size(expected_size, actual, before_delete=True)
        return matches[0]["fid"]


def _collect(adapter: Any, work_path: str, *, max_depth: int = 4, max_files: int = 5000) -> tuple[list[dict[str, Any]], int]:
    """返回 (files, total_bytes)；files 里 rel 是相对 work_path 的路径（复用公共跨盘遍历骨架）。"""
    from app.extensions.runtime.sync_target_paths import check_native_files
    from app.services.transfer_pipeline_common import collect_cloud_tree_files

    files, total = collect_cloud_tree_files(
        lambda p: _list_entries(adapter, p),
        _clean(work_path),
        max_depth=max_depth,
        max_files=max_files,
    )
    check_native_files(adapter, files)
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


def _resolve_local_dl_base_url() -> str:
    """v3.0.0+ 解析容器内本机 `/dl/` 入口：优先 MIGRATE_DL_BASE_URL，否则解析 DATAPLANE_LISTEN 端口（默认 :5115，绝不误用宿主机 WEB_PORT）。"""
    import os

    raw = str(getattr(settings, "migrate_dl_base_url", "") or "").strip().rstrip("/")
    if raw:
        return raw
    listen_raw = str(os.getenv("DATAPLANE_LISTEN") or ":5115").strip()
    port_part = listen_raw.rsplit(":", 1)[-1].strip() if ":" in listen_raw else listen_raw
    port = port_part if port_part.isdigit() and 1 <= int(port_part) <= 65535 else "5115"
    return f"http://127.0.0.1:{port}"


_STREAM_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _lookup_cached_pick_code(account_id: int, fid: str) -> str:
    """路径可能已被其他文件复用，115 提取码只能按源账号与文件标识查询。"""
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

    try:
        with SessionLocal() as db:
            code = db.execute(
                select(DriveAccountLsdirCache.pick_code).where(
                    DriveAccountLsdirCache.account_id == account_id,
                    DriveAccountLsdirCache.fid == fid,
                )
            ).scalar_one_or_none()
            return str(code or "").strip()
    except Exception as exc:
        logger.debug("migrate lookup cached pick_code skipped fid=%s err=%s", fid, exc)
        return ""


def _build_source_dl_urls(src_row: Any, src_adapter: Any, *, fid: str) -> Iterator[tuple[str, dict[str, str]]]:
    """只提供所选账号按文件标识解析的直链。文件路径仅供错误提示使用。"""
    account_id = int(getattr(src_row, "id", 0) or 0)
    if account_id <= 0 or getattr(src_adapter, "account_id", None) != account_id:
        raise RuntimeError("无法确认源网盘账号，已停止读取")
    if not isinstance(fid, str) or not fid.strip():
        raise RuntimeError("缺少源文件标识，已停止读取")

    errors = []
    for method in ("get_download_info_by_fid", "get_download_url_by_fid"):
        resolve = getattr(src_adapter, method, None)
        if not callable(resolve):
            continue
        try:
            params = inspect.signature(resolve).parameters
            kwargs = {"user_agent": _STREAM_USER_AGENT} if "user_agent" in params else {}
            if "pickcode" in params:
                code = _lookup_cached_pick_code(account_id, fid)
                if code:
                    kwargs["pickcode"] = code
            result = resolve(fid, **kwargs)
        except Exception as exc:
            errors.append(f"{method}: {type(exc).__name__}: {exc}")
            continue
        headers = {"User-Agent": _STREAM_USER_AGENT}
        if isinstance(result, dict):
            if result.get("fid") is not None and str(result["fid"]) != fid:
                raise RuntimeError("网盘返回的源文件标识与所选文件不一致")
            if isinstance(result.get("headers"), dict):
                headers.update({str(k): str(v).strip() for k, v in result["headers"].items()
                                if k and v is not None and str(v).strip()})
            result = result.get("url") or result.get("download_url")
        if isinstance(result, str) and result.strip():
            yield result.strip(), headers
        else:
            errors.append(f"{method} 未返回有效下载地址")
    if errors:
        raise RuntimeError("；".join(errors))


def _open_source_stream(
    src_row: Any,
    src_adapter: Any,
    *,
    full_path: str,
    fid: str,
    byte_range: tuple[int, int] | None = None,
) -> requests.Response:
    """整文件、重试和分段读取使用同一账号与文件标识校验。"""
    from app.core.net_safety import scrub_sensitive_text

    error = "适配器未提供可用下载地址"
    try:
        for url, headers in _build_source_dl_urls(src_row, src_adapter, fid=fid):
            if byte_range:
                headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
            resp = requests.get(url, headers=headers, timeout=(15, 30 if byte_range else 180), stream=True)
            if resp.status_code == 200 and (not byte_range or byte_range[0] == 0):
                return resp
            if byte_range and resp.status_code == 206:
                return resp
            error = f"HTTP {resp.status_code}"
            resp.close()
    except DetachedInstanceError as exc:
        raise ApiError(code="NATIVE_SOURCE_ROW_DETACHED", message="内部状态错误：账号对象已失效，请重试",
                       http_status=500) from exc
    except (RuntimeError, requests.RequestException) as exc:
        error = scrub_sensitive_text(str(exc))
    raise RuntimeError(f"无法读取源文件流 {full_path}：{error}")


def _read_source_range(
    src_row: Any,
    src_adapter: Any,
    *,
    full_path: str,
    fid: str,
    start: int,
    end: int,
) -> bytes:
    """115 二次校验。服务端忽略从零开始的 Range 时，仍只读取指定长度。"""
    start, end = int(start), int(end)
    if start < 0 or end < start:
        raise ValueError("源文件读取范围无效")
    with _open_source_stream(src_row, src_adapter, full_path=full_path, fid=fid, byte_range=(start, end)) as resp:
        remaining = end - start + 1
        result = bytearray()
        for chunk in resp.iter_content(chunk_size=16384):
            result.extend(chunk[:remaining])
            remaining -= min(len(chunk), remaining)
            if not remaining:
                return bytes(result)
    raise RuntimeError("源文件分段读取不完整，已停止传输")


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


def _validate_native_target(drive_type, same_account, src_path, dst_path):
    from app.extensions.adapters.adapter_factory import AdapterFactory

    drive_type = drive_type.strip().lower()
    if same_account:
        src, dst = src_path.rstrip("/"), dst_path.rstrip("/")
        if (src + "/").startswith(dst + "/") or (dst + "/").startswith(src + "/"):
            raise bad_request("MIGRATE_SAME_ACCOUNT", "同账号整理的源目录和目标目录不能相同或相互包含")
        if not AdapterFactory.supports_move(drive_type):
            raise bad_request("MIGRATE_BACKEND_UNSUPPORTED", "该网盘不支持同账号快速移动")
    elif drive_type not in NATIVE_SUPPORTED_DST_DRIVES:
        raise bad_request("MIGRATE_BACKEND_UNSUPPORTED", "跨盘搬运目标仅支持天翼云盘、115 网盘和移动云盘")


def _finish_migration(db, job_id, detail, src_row, dst_row, verified, done_items, done_bytes):
    from app.services.storage_mutation_migrate import retire_migrated_files

    detail.update(stage="hooks", done_items=done_items, done_bytes=done_bytes, progress=100.0)
    if detail.get("hooks_done"):
        return
    hooks = _run_hooks(db, job_id=job_id, detail=detail)
    if detail.get("delete_src") and detail.get("native_move"):
        hooks["delete_src"] = {"ok": True, "reason": "native_move"}
    elif detail.get("delete_src"):
        if not hooks["lsdir"]["ok"]:
            raise RuntimeError("目标目录未刷新，已保留源文件")
        if not detail.get("switch_strm"):
            from app.services.storage_mutation_target import requires_strm
            if requires_strm(db, dst_row.id, (dest["path"] for _, dest in verified)):
                raise RuntimeError("未启用播放链接切换，已保留源文件")
        hooks["delete_src"] = retire_migrated_files(db, job_id, src_row, dst_row, verified, total=done_items)
        if not hooks["delete_src"]["ok"]:
            raise RuntimeError("部分文件未完成核验，源文件未回收")
        if detail.get("switch_strm"):
            hooks["emby"] = _refresh_emby(db, paths=[detail["src_path"], detail["dst_path"]])
    detail.update(hooks=hooks, hooks_done=True)


def _job_source_account(db: Session, detail: dict[str, Any]) -> SimpleNamespace:
    row = _snapshot_account(_account(db, detail.get("src_account")))
    if detail.get("src_account_id", row.id) != row.id:
        raise RuntimeError("排队期间源网盘账号已变化，已停止搬迁")
    return row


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
        overwrite = detail.get("conflict_policy") == "overwrite"

        src_row = _job_source_account(db, detail)
        dst_row = _snapshot_account(_account(db, dst_account))
        dst_drive_type = str(dst_row.drive_type or "").strip().lower()
        same_account_move = int(src_row.id) == int(dst_row.id)
        src_account_key = normalize_account_key(src_row.name)
        dst_account_key = normalize_account_key(dst_row.name)
        src_adapter, _ = resolve_write_adapter(db, src_account)
        dst_adapter = src_adapter if same_account_move else resolve_write_adapter(db, dst_account)[0]
        db.commit()  # 释放读事务再进入长耗时流式搬运

        verified = []
        _validate_native_target(dst_drive_type, same_account_move, src_path, dst_path)
        if same_account_move:
            detail["native_move"] = True
        total_items = len(files)
        total_bytes = sum(int(f.get("size") or 0) for f in files)
        done_items = done_bytes_base = 0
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
                    if already_exists and detail.get("delete_src"):
                        raise RuntimeError("目标已存在，同盘移动已中止，源文件已保留")
                    if not already_exists:
                        mv_res = dst_adapter.move_files([fid], parent_fid)
                        if isinstance(mv_res, dict) and mv_res.get("code") not in (None, 0, "0"):
                            raise RuntimeError(f"同盘移动失败：{mv_res.get('message') or mv_res.get('code')}")
                        landed, verify_err = applier.verify_move_landed(
                            dst_adapter,
                            parent_fid,
                            moved_fid=fid,
                            expected_name=file_name,
                        )
                        if not landed:
                            raise RuntimeError(verify_err)
                        if detail.get("delete_src"):
                            verify_native_upload(dst_adapter, dst_dir, file_name, size, mv_res, delete_source=True)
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
            upload_result = None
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
                        upload_result = r_res
                        logger.info("migrate native 秒传命中，跳过流式传输 dst=%s file=%s size=%s", dst_drive_type, rel, size)
            except Exception as rapid_exc:
                logger.debug("migrate native 秒传探测失败，自动回退流式上传 dst=%s file=%s err=%s", dst_drive_type, rel, rapid_exc)

            if upload_result is None:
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
                        upload_result = cloud115_upload.upload_stream(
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
                        upload_result = cloud139_upload.upload_stream(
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
                        upload_size = int(resp.headers.get("Content-Length") or size) or size
                        upload_result = cloud189_upload.upload_stream(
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

            mark_account_write_epoch(dst_account_key, paths=[dst_dir])
            dst_fid = verify_native_upload(dst_adapter, dst_dir, file_name, size, upload_result,
                                           delete_source=bool(detail.get("delete_src")))
            if detail.get("delete_src") and fid and dst_fid and size > 0:
                verified.append((dict(path=full_src, fid=fid, size=size, recycle=True),
                                 dict(path=full_dst, fid=dst_fid, size=size)))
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

        _finish_migration(db, job_id, detail, src_row, dst_row, verified, done_items, done_bytes_base)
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
    src_account_id = int(src_row.id)
    dst_row = _account(db, preview["dst_account"])
    dst_drive_type = str(getattr(dst_row, "drive_type", "") or "").strip()
    same_account_move = int(src_row.id) == int(dst_row.id)
    if backend == "dl302":
        raise bad_request(
            "MIGRATE_BACKEND_UNAVAILABLE",
            "内置 Go dl302 已于 v2.33.0 彻底移除，跨盘搬运请改用 transfer_backend=native（支持目标：天翼云盘 cloud189、115 网盘，以及同账号内快速整理）",
        )
    if backend == "native":
        _validate_native_target(dst_drive_type, same_account_move, preview["src_path"], preview["dst_path"])

    files_for_native: list[dict[str, Any]] = []
    if backend == "native":
        src_adapter, _ = resolve_write_adapter(db, preview["src_account"])
        if not same_account_move and getattr(src_adapter, "account_id", None) != src_account_id:
            raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", "无法确认源网盘账号，已停止搬迁")
        files_for_native, _ = _collect(src_adapter, preview["src_path"])

    detail = {
        "stage": "submitting",
        "scope": preview["scope"],
        "transfer_backend": backend,
        "src_account": preview["src_account"],
        "src_account_id": src_account_id,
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

    raise bad_request(
        "MIGRATE_BACKEND_UNAVAILABLE",
        f"不支持的搬迁后端：{backend}（内置 Go dl302 已移除，请使用 native）",
    )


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
            from app.core.path_utils import write_world_readable_text

            write_world_readable_text(fpath, updated)
            changed += 1
    return {
        "ok": True,
        "scanned": scanned,
        "changed": changed,
        "root": matched_roots[0] if matched_roots else str(root / clean_rel),
    }


def _refresh_emby(db: Session, *, paths: list[str] | None = None) -> list[dict[str, Any]]:
    """v2.66.0: 严格传局部路径刷新外部媒体库，严禁无 paths 裸调全服 /Library/Refresh。"""
    clean_paths = [str(p).strip() for p in (paths or []) if str(p or "").strip()]
    if not clean_paths:
        return []
    from app.services.storage_mutation_bus import emit_simple_mutation

    emit_simple_mutation(source="library_migrate", ops=["move"], paths=clean_paths, rebuild_strm=False, refresh_media=False)
    results: list[dict[str, Any]] = []
    targets = db.execute(
        select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))
    ).scalars().all()
    for target in targets:
        try:
            outcome = media_refresh.refresh_target(db, target, paths=clean_paths, trigger="library_migrate")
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
    deferred = detail.get("delete_src") and not detail.get("native_move")
    if detail.get("switch_strm") and not deferred:
        try:
            # P1-1 (B-02): 外部独立会话刷完 lsdir 缓存后刷新事务快照，避免 MySQL 读旧缓存
            db.rollback()
            db.expire_all()
            strm = rebuild_dl302_strm(db, trigger="library_migrate")
            hooks["strm"] = {"ok": bool(strm.get("ok", True)), "added": strm.get("added_files"), "total": strm.get("total_files")}
        except Exception as exc:
            logger.warning("migrate 重建 STRM 失败 job=%s: %s", job_id, exc)
            hooks["strm"] = {"ok": False, "error": str(exc)[:200]}
    if detail.get("switch_strm"):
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
        migrate_refresh_paths = [p for p in (dst_path, str(detail.get("src_path") or "")) if str(p or "").strip()]
        hooks["emby"] = [] if deferred else _refresh_emby(db, paths=migrate_refresh_paths)
    else:
        # D-22: switch_strm=false 时绝不触发全量 STRM 重建或刷库，避免为测试/隔离目录生成死链 .strm
        hooks["strm"] = {"ok": True, "skipped": True, "reason": "switch_strm=false"}
        hooks["emby"] = []
    return hooks


def refresh_job(db: Session, job_id: int, *, run_hooks: bool = True) -> dict[str, Any]:
    _ = run_hooks
    row = db.get(OperationLog, job_id)
    if row is None:
        raise bad_request("MIGRATE_JOB_NOT_FOUND", "搬迁任务不存在")
    detail = _job_detail(row)
    return {"ok": True, "job_id": job_id, "status": row.status, "detail": detail}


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
