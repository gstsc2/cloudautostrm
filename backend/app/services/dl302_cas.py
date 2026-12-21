from __future__ import annotations

import logging
from pathlib import PurePosixPath

from sqlalchemy import or_, select

from app.core.errors import ApiError, bad_request, not_found
from app.core.path_utils import escape_like as _escape_like_pattern
from app.core.settings import settings
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import core_client
from app.services.drive_account_lsdir_refresh_status import KIND_CAS_OUTPUT, KIND_TARGETED
from app.services.drive_account_lsdir_scan import (
    refresh_drive_account_lsdir_paths,
    trigger_drive_account_lsdir_refresh_async,
)
from app.services.dl302_settings import extract_dl302_cas_base_paths, inspect_dl302_account_capability


logger = logging.getLogger(__name__)


_DL302_PARSE_TIME_HINT = "（dl302 无法解析该时间字段：通常是同步根目录配置异常，或网盘返回的文件时间为空）"


def _humanize_dl302_error(raw: object) -> str:
    """R2-159：dl302 的时间解析报错对用户完全不可读，加一句中文说明。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("parse time"):
        return f"{text}{_DL302_PARSE_TIME_HINT}"
    return text


def _normalize_media_base_path(raw: object) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        normalized = str(PurePosixPath(text))
    except Exception as _exc:
        logger.debug("handled exception at services/dl302_cas.py:42: %s", _exc)
        return None
    if not normalized.startswith("/"):
        normalized = "/" + normalized.lstrip("/")
    return normalized.rstrip("/") or "/"


def _extract_account_media_base_paths(account: DriveAccount) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for raw in extract_dl302_cas_base_paths(account):
        path = _normalize_media_base_path(raw)
        if not path or path in seen:
            continue
        seen.add(path)
        paths.append(path)
    return paths


extract_account_media_base_paths = _extract_account_media_base_paths


def _is_within_any_base(path: str, base_paths: list[str]) -> bool:
    if not base_paths:
        return False
    normalized_path = _normalize_media_base_path(path)
    if not normalized_path:
        return False
    for base_path in base_paths:
        normalized_base = _normalize_media_base_path(base_path)
        if not normalized_base:
            continue
        if normalized_base == "/" or normalized_path == normalized_base or normalized_path.startswith(normalized_base + "/"):
            return True
    return False


def _require_native_cas_enabled(action: str) -> None:
    """v2.33.0 已彻底移除内置 Go dl302/gRPC 引擎，CAS 仅支持内置纯 Python 引擎。"""
    raise ApiError(
        code="DL302_RPC_UNAVAILABLE",
        message=f"内置纯 Python CAS 引擎已禁用，无法执行{action}（Go dl302 gRPC 引擎已于 v2.33.0 移除）",
        http_status=503,
        detail="请确保 CAS_BACKEND=native（默认开启）",
    )


def _ensure_cas_available_for_action(action: str) -> None:
    mode = core_client.get_core_mode()
    if mode == "absent":
        core_client.raise_core_unavailable("原生 CAS 引擎")
    if mode == "inprocess" and not core_client.is_native_cas_enabled_runtime():
        _require_native_cas_enabled(action)


from app.services.media_parser.types import VIDEO_EXTS as _CAS_VIDEO_EXTS


def collect_cas_target_files(
    db,
    *,
    account_id: int,
    base_paths: list[str],
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
) -> list[dict[str, object]]:
    """纯 Shell DB 辅助：从本地 lsdir 缓存筛选待检查的视频候选文件（供 CAS 自动化使用，游标分页防大表 OOM）。"""
    norm_bases = ["/" + str(b or "").strip().strip("/") for b in base_paths if str(b or "").strip()]
    norm_dirs = ["/" + str(d or "").strip().strip("/") for d in (dir_paths or []) if str(d or "").strip()]
    norm_files = {"/" + str(f or "").strip().strip("/") for f in (file_paths or []) if str(f or "").strip()}
    is_delta = bool(norm_dirs or norm_files)

    base_clauses: list[object] = []
    if norm_bases and "/" not in norm_bases:
        for b in norm_bases:
            esc = _escape_like_pattern(b)
            base_clauses.append(
                (DriveAccountLsdirCache.full_path == b)
                | (DriveAccountLsdirCache.full_path.like(f"{esc}/%", escape="\\"))
            )

    delta_clauses: list[object] = []
    if is_delta and "/" not in norm_dirs:
        if norm_files and len(norm_files) <= 500:
            delta_clauses.append(DriveAccountLsdirCache.full_path.in_(list(norm_files)))
        if norm_dirs and len(norm_dirs) <= 100:
            for d in norm_dirs:
                esc_d = _escape_like_pattern(d)
                delta_clauses.append(
                    (DriveAccountLsdirCache.full_path == d)
                    | (DriveAccountLsdirCache.full_path.like(f"{esc_d}/%", escape="\\"))
                )
        if (norm_files and len(norm_files) > 500) or (norm_dirs and len(norm_dirs) > 100):
            delta_clauses = []

    out: list[dict[str, object]] = []
    last_id = 0
    batch_size = 2000
    while True:
        stmt = (
            select(
                DriveAccountLsdirCache.id,
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.fid,
                DriveAccountLsdirCache.name,
                DriveAccountLsdirCache.size,
            )
            .where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.is_dir.is_(False),
                DriveAccountLsdirCache.id > last_id,
            )
        )
        if base_clauses:
            stmt = stmt.where(or_(*base_clauses))
        if delta_clauses:
            stmt = stmt.where(or_(*delta_clauses))
        stmt = stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(batch_size)
        rows = db.execute(stmt).all()
        if not rows:
            break
        for row_id, raw_fp, raw_fid, raw_name, raw_size in rows:
            last_id = int(row_id or 0)
            fp = "/" + str(raw_fp or "").strip().strip("/")
            suffix = PurePosixPath(fp).suffix.lower()
            if suffix not in _CAS_VIDEO_EXTS:
                continue
            if norm_bases and not any(b == "/" or fp == b or fp.startswith(b + "/") for b in norm_bases):
                continue
            if is_delta:
                matched_file = fp in norm_files
                matched_dir = any(d == "/" or fp == d or fp.startswith(d + "/") for d in norm_dirs)
                if not (matched_file or matched_dir):
                    continue
            out.append(
                {
                    "file_id": str(raw_fid or ""),
                    "file_path": fp,
                    "name": str(raw_name or PurePosixPath(fp).name),
                    "size": int(raw_size or 0),
                }
            )
        if len(rows) < batch_size:
            break
    out.sort(key=lambda item: str(item["file_path"]))
    return out


def _wrap_dl302_rpc_error(exc: Exception, *, action: str) -> ApiError:
    if isinstance(exc, ApiError):
        return exc
    code_fn = getattr(exc, "code", None)
    details_fn = getattr(exc, "details", None)
    if callable(code_fn) and callable(details_fn):
        status_code = code_fn()
        status_name = str(getattr(status_code, "name", status_code) or "").upper()
        rpc_details = str(details_fn() or "")
        detail = str(exc).strip() or None
        if status_name == "NOT_FOUND" or "not found" in rpc_details.lower():
            return not_found("DL302_CAS_TASK_NOT_FOUND", "CAS 任务不存在")
        if status_name == "INVALID_ARGUMENT":
            return bad_request("DL302_CAS_INVALID_ARGUMENT", f"dl302 {action}参数无效", detail=detail)
        if status_name == "DEADLINE_EXCEEDED":
            return ApiError(code="DL302_RPC_TIMEOUT", message=f"dl302 {action}超时", http_status=504, detail=detail)
        if status_name == "UNAVAILABLE":
            return ApiError(code="DL302_RPC_UNAVAILABLE", message="dl302 服务不可用", http_status=503, detail=detail)
        return ApiError(code="DL302_RPC_FAILED", message=f"dl302 {action}失败", http_status=502, detail=detail)
    detail = str(exc).strip() or None
    if detail == "task not found":
        return not_found("DL302_CAS_TASK_NOT_FOUND", "CAS 任务不存在")
    return ApiError(code="DL302_RPC_FAILED", message=f"dl302 {action}失败", http_status=502, detail=detail)


def _normalize_relative_dir(raw: object) -> str | None:
    text = str(raw or "").strip().strip("/")
    if not text:
        return None
    try:
        normalized = str(PurePosixPath(text)).strip().strip("/")
    except Exception as exc:
        logger.debug("规范化 CAS 相对目录失败 raw=%r err=%s", raw, exc)
        return None
    if not normalized or normalized == ".":
        return None
    return normalized


def _task_to_dict(task) -> dict[str, object]:
    if task is None:
        return {}
    return {
        "id": int(getattr(task, "id", 0) or 0),
        "task_id": str(getattr(task, "task_id", "") or ""),
        "drive_type": str(getattr(task, "drive_type", "") or ""),
        "account": str(getattr(task, "account", "") or ""),
        "base_path": str(getattr(task, "base_path", "") or ""),
        "status": str(getattr(task, "status", "pending") or "pending"),
        "total_items": int(getattr(task, "total_items", 0) or 0),
        "done_items": int(getattr(task, "done_items", 0) or 0),
        "failed_items": int(getattr(task, "failed_items", 0) or 0),
        "skipped_items": int(getattr(task, "skipped_items", 0) or 0),
        "total_bytes": int(getattr(task, "total_bytes", 0) or 0),
        "done_bytes": int(getattr(task, "done_bytes", 0) or 0),
        "current_item_id": int(getattr(task, "current_item_id", 0) or 0),
        "last_error": _humanize_dl302_error(getattr(task, "last_error", "")),
        "created_at": str(getattr(task, "created_at", "") or "") or None,
        "updated_at": str(getattr(task, "updated_at", "") or "") or None,
        "finished_at": str(getattr(task, "finished_at", "") or "") or None,
    }


def _task_item_to_dict(item) -> dict[str, object]:
    return {
        "id": int(getattr(item, "id", 0) or 0),
        "task_id": str(getattr(item, "task_id", "") or ""),
        "file_id": str(getattr(item, "file_id", "") or ""),
        "file_path": str(getattr(item, "file_path", "") or ""),
        "name": str(getattr(item, "name", "") or ""),
        "size": int(getattr(item, "size", 0) or 0),
        "status": str(getattr(item, "status", "pending") or "pending"),
        "stage": str(getattr(item, "stage", "") or ""),
        "stage_done": int(getattr(item, "stage_done", 0) or 0),
        "stage_total": int(getattr(item, "stage_total", 0) or 0),
        "retry_count": int(getattr(item, "retry_count", 0) or 0),
        "last_error": _humanize_dl302_error(getattr(item, "last_error", "")),
        "error_class": str(getattr(item, "error_class", "") or ""),
        "rapid_drive_types": str(getattr(item, "rapid_drive_types", "") or ""),
    }


def resolve_account(
    account_id: int,
    db,
    *,
    require_media_base_path: bool = False,
    require_enabled: bool = False,
) -> DriveAccount:
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        raise not_found("DL302_CAS_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    drive_type = str(getattr(account, "drive_type", "") or "").strip()
    if drive_type not in {"115", "123pan", "aliyun", "cloud139", "cloud189", "quark", "uc", "guangya"}:
        raise bad_request("DL302_CAS_DRIVE_UNSUPPORTED", "当前账号类型不支持 CAS 生成")
    cap = inspect_dl302_account_capability(account)
    if not bool(cap.get("supports_cas_source", cap.get("supports_cas", True))):
        reason = str(cap.get("unsupported_reason") or "").strip()
        if reason in {"tv_only_no_cookie", "cookie_missing"}:
            raise bad_request(
                "DRIVE_ACCOUNT_COOKIE_MISSING",
                f"账号「{account.name}」缺少网页 Cookie（当前为 TV 扫码模式），不支持 302/CAS，请先重新扫码获取网页 Cookie 或手动粘贴浏览器 Cookie",
            )
        raise bad_request(
            "DL302_CAS_DRIVE_UNSUPPORTED",
            f"账号「{account.name}」（{drive_type}）当前不支持作为 CAS 源盘生成",
        )
    media_base_paths = _extract_account_media_base_paths(account)
    if require_media_base_path and not media_base_paths:
        raise bad_request("DL302_CAS_302_PATH_REQUIRED", "当前账号未配置 STRM 扫描路径")
    if require_enabled and not bool(getattr(account, "enabled", False)):
        raise bad_request("DL302_CAS_ACCOUNT_DISABLED", "当前账号未启用")
    return account


_resolve_account = resolve_account


def _ensure_media_lsdir_cache_ready(
    db,
    account: DriveAccount,
    *,
    media_base_paths: list[str],
    source: str,
) -> None:

    from app.services.drive_account_lsdir_cache import get_drive_account_lsdir_cache_subtree_stats

    account_id = int(getattr(account, "id", 0) or 0)
    ready_paths: list[str] = []
    empty_paths: list[str] = []
    for base_path in media_base_paths:
        stats = get_drive_account_lsdir_cache_subtree_stats(db, account_id=account_id, full_path=base_path)
        if int(stats.get("file_total") or 0) > 0:
            ready_paths.append(base_path)
        else:
            empty_paths.append(base_path)
    if not empty_paths:
        return
    if ready_paths:
        # R2-158：只要有一个根目录已有缓存就放行。像天翼的 /转存目录 本身是空目录，
        # 旧逻辑要求“每个根都有文件”，会让 CAS 永久提交不了。空根这里尽力补一次刷新，不再阻塞。
        for base_path in empty_paths:
            try:
                trigger_drive_account_lsdir_refresh_async(
                    account_id,
                    savepath=base_path,
                    relative_dir_paths=[],
                    recursive_savepath=True,
                    source=source,
                    max_wait_seconds=1800.0,
                    include_cas_root_dir=True,
                    status_kind=KIND_TARGETED,
                    skip_if_duplicate=True,
                )
            except Exception as exc:
                logger.warning(
                    "空根目录缓存刷新入队失败（不阻塞 CAS）account_id=%s path=%s: %s",
                    account_id,
                    base_path,
                    exc,
                )
        return

    queued = rejected = False
    for base_path in empty_paths:
        outcome = {}
        queued = trigger_drive_account_lsdir_refresh_async(
            account_id, outcome=outcome,
            savepath=base_path,
            relative_dir_paths=[],
            recursive_savepath=True,
            source=source,
            max_wait_seconds=1800.0,
            include_cas_root_dir=True,
            status_kind=KIND_TARGETED,
            skip_if_duplicate=True,
        ) or queued
        rejected |= outcome.get("reason") in {"queue_full", "cancelled"}
    hint = "，已自动触发缓存刷新，请待账号缓存刷新完成后重试" if queued else "，账号缓存刷新正在进行中，请等待完成后重试"
    if rejected:
        hint = "，存在未能入队的目录，请稍后重试"
    raise bad_request(
        "DL302_CAS_LSDIR_CACHE_NOT_READY",
        f"媒体目录缓存为空：{', '.join(empty_paths)}{hint}",
    )


def _ensure_delta_lsdir_cache_ready(
    db,
    account: DriveAccount,
    *,
    base_path: str,
    dir_paths: list[str],
    file_paths: list[str],
    source: str,
) -> None:

    from app.services.drive_account_lsdir_cache import get_drive_account_lsdir_cache_subtree_stats

    account_id = int(getattr(account, "id", 0) or 0)
    target_dirs: set[str] = {str(item or "").strip() for item in dir_paths if str(item or "").strip()}
    for raw in file_paths:
        text = str(raw or "").strip()
        if not text:
            continue
        target_dirs.add(str(PurePosixPath(text).parent))

    missing_relative_dirs: list[str] = []
    for full_path in sorted(target_dirs):
        stats = get_drive_account_lsdir_cache_subtree_stats(db, account_id=account_id, full_path=full_path)
        if int(stats.get("entry_total") or 0) > 0:
            continue
        relative = _relative_to_base(full_path, base_path)
        if relative is None:
            continue
        missing_relative_dirs.append(relative)
    if not missing_relative_dirs:
        return

    try:
        refresh_drive_account_lsdir_paths(
            account_id,
            savepath=base_path,
            relative_dir_paths=missing_relative_dirs,
            recursive_savepath=False,
            source=source,
            wait_if_busy=True,
            max_wait_seconds=300.0,
            include_cas_root_dir=False,
            status_kind=KIND_TARGETED,
        )
    except Exception as exc:
        logger.warning(
            "dl302 cas delta pre-refresh failed account_id=%s base_path=%s dirs=%s err=%s",
            account_id,
            base_path,
            missing_relative_dirs,
            str(exc).strip() or type(exc).__name__,
        )


def _relative_to_base(full_path: str, base_path: str) -> str | None:
    normalized_full = _normalize_media_base_path(full_path)
    normalized_base = _normalize_media_base_path(base_path)
    if not normalized_full or not normalized_base:
        return None
    if normalized_full == normalized_base:
        return ""
    prefix = normalized_base if normalized_base.endswith("/") else f"{normalized_base}/"
    if not normalized_full.startswith(prefix):
        return None
    return normalized_full[len(prefix):].strip("/") or ""


def submit_dl302_cas_task(account_id: int, db, *, fast_compute: bool = False) -> dict[str, object]:
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    if core_client.get_core_mode() == "absent":
        core_client.raise_core_unavailable("原生 CAS 引擎")

    config = load_dl302_config(get_or_create_dl302_setting(db))
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    if not cas_root_dir:
        raise bad_request("DL302_CAS_ROOT_DIR_REQUIRED", "请先配置 CAS 文件生成目录")
    account = _resolve_account(account_id, db, require_media_base_path=True, require_enabled=True)
    media_base_paths = _extract_account_media_base_paths(account)
    _ensure_media_lsdir_cache_ready(
        db,
        account,
        media_base_paths=media_base_paths,
        source=f"dl302.cas.submit:{int(account_id)}",
    )
    _ensure_cas_available_for_action("CAS 任务提交")
    return core_client.submit_cas_task(
        db,
        account=account,
        base_paths=media_base_paths,
        cas_root_dir=cas_root_dir,
        fast_compute=bool(fast_compute),
    )


def refresh_dl302_cas_output_directory_cache(
    db,
    *,
    drive_type: str,
    account: str,
    task_id: str = "",
    relative_dir_paths: list[str] | None = None,
) -> dict[str, object]:
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    drive_type_text = str(drive_type or "").strip()
    account_name = str(account or "").strip()
    if not drive_type_text or not account_name:
        raise bad_request("DL302_CAS_REFRESH_ACCOUNT_REQUIRED", "驱动类型和账号名称不能为空")

    row = (
        db.query(DriveAccount)
        .filter(
            DriveAccount.drive_type == drive_type_text,
            DriveAccount.name == account_name,
        )
        .order_by(DriveAccount.enabled.desc(), DriveAccount.id.asc())
        .first()
    )
    if row is None:
        raise not_found("DL302_CAS_REFRESH_ACCOUNT_NOT_FOUND", "未找到对应的网盘账号")

    config = load_dl302_config(get_or_create_dl302_setting(db))
    cas_root_dir = _normalize_media_base_path(config.get("cas_root_dir"))
    if not cas_root_dir:
        raise bad_request("DL302_CAS_ROOT_DIR_REQUIRED", "请先配置 CAS 文件生成目录")

    normalized_relative_dirs: list[str] = []
    seen_relative_dirs: set[str] = set()
    for raw in relative_dir_paths or []:
        normalized = _normalize_relative_dir(raw)
        if not normalized or normalized in seen_relative_dirs:
            continue
        seen_relative_dirs.add(normalized)
        normalized_relative_dirs.append(normalized)

    recursive_savepath = not normalized_relative_dirs

    account_id = int(getattr(row, "id", 0) or 0)
    outcome = {}
    queued = trigger_drive_account_lsdir_refresh_async(
        account_id, outcome=outcome,
        savepath=cas_root_dir,
        relative_dir_paths=normalized_relative_dirs,
        recursive_savepath=recursive_savepath,
        source=f"dl302.cas.done:{str(task_id or '').strip() or 'unknown'}",
        max_wait_seconds=600.0,
        include_cas_root_dir=False,
        status_kind=KIND_CAS_OUTPUT,
        skip_if_duplicate=True,
    )
    reason = outcome.get("reason", "queued" if queued else "duplicate")
    messages = {
        "queued": "CAS 输出目录缓存刷新已入队",
        "merged": "CAS 输出目录缓存刷新已合并到待执行任务",
        "duplicate": "相同的 CAS 输出目录缓存刷新正在进行中",
        "queue_full": "刷新队列已满，本次未入队，请稍后重试",
        "cancelled": "刷新任务已取消，请稍后重试",
    }
    return {
        "ok": bool(queued) or reason == "duplicate",
        "reason": reason,
        "account_id": account_id,
        "drive_type": drive_type_text,
        "account": account_name,
        "savepath": cas_root_dir,
        "relative_dir_paths": normalized_relative_dirs,
        "queued": bool(queued),
        "recursive": bool(recursive_savepath),
        "scanned_dirs": 0,
        "cached_items": 0,
        "message": messages[reason],
    }


def _is_cas_root_maintained_by_base_scan(
    cas_root_dir: str,
    *,
    cache_base_path: str | None,
    static_base_path: str | None,
) -> bool:
    from app.services.drive_account_lsdir_cache import is_same_or_child_path

    for base_path in (cache_base_path, static_base_path):
        normalized_base = _normalize_media_base_path(base_path)
        if not normalized_base:
            continue
        if is_same_or_child_path(parent_path=normalized_base, child_path=cas_root_dir):
            return True
    return False


def handle_dl302_cas_root_dir_change(
    db,
    *,
    previous_cas_root_dir: object,
    current_cas_root_dir: object,
    source: str = "dl302.config.cas_root_dir",
) -> dict[str, object]:

    from app.services.drive_account_lsdir_cache import delete_drive_account_lsdir_cache_subtree_by_path
    from app.services.dl302_settings import extract_dl302_cache_base_path, extract_dl302_static_cache_base_path

    previous_root = _normalize_media_base_path(previous_cas_root_dir)
    current_root = _normalize_media_base_path(current_cas_root_dir)
    result: dict[str, object] = {
        "changed": False,
        "previous_cas_root_dir": previous_root or "",
        "cas_root_dir": current_root or "",
        "purged_account_ids": [],
        "purged_entries": 0,
        "queued_account_ids": [],
        "skipped_account_ids": [],
    }
    if previous_root == current_root:
        return result
    result["changed"] = True

    accounts = db.query(DriveAccount).order_by(DriveAccount.id.asc()).all()
    account_scopes: list[tuple[int, DriveAccount, str | None, str | None]] = []
    for account in accounts:
        account_id = int(getattr(account, "id", 0) or 0)
        if account_id <= 0:
            continue
        account_scopes.append(
            (
                account_id,
                account,
                extract_dl302_cache_base_path(account),
                extract_dl302_static_cache_base_path(account),
            )
        )

    purged_entries = 0
    purged_account_ids: list[int] = []
    if previous_root and previous_root != "/":
        for account_id, _account, cache_base_path, static_base_path in account_scopes:
            if _is_cas_root_maintained_by_base_scan(
                previous_root,
                cache_base_path=cache_base_path,
                static_base_path=static_base_path,
            ):
                continue
            removed = delete_drive_account_lsdir_cache_subtree_by_path(
                db,
                account_id=account_id,
                full_path=previous_root,
            )
            if removed > 0:
                purged_entries += removed
                purged_account_ids.append(account_id)
        if purged_entries:
            db.commit()
    result["purged_entries"] = purged_entries
    result["purged_account_ids"] = purged_account_ids

    if not current_root or current_root == "/":
        return result

    queued_account_ids: list[int] = []
    skipped_account_ids: list[int] = []
    for account_id, account, cache_base_path, _static_base_path in account_scopes:
        if not bool(getattr(account, "enabled", False)):
            continue
        if not cache_base_path and not _extract_account_media_base_paths(account):
            continue
        queued = trigger_drive_account_lsdir_refresh_async(
            account_id,
            savepath=current_root,
            relative_dir_paths=[],
            recursive_savepath=True,
            source=source,
            max_wait_seconds=1800.0,
            include_cas_root_dir=False,
            status_kind=KIND_CAS_OUTPUT,
            skip_if_duplicate=True,
        )
        if queued:
            queued_account_ids.append(account_id)
        else:
            skipped_account_ids.append(account_id)
    result["queued_account_ids"] = queued_account_ids
    result["skipped_account_ids"] = skipped_account_ids
    return result


def submit_dl302_cas_task_delta(
    account_id: int,
    db,
    *,
    base_path: str | None = None,
    dir_paths: list[str] | None,
    file_paths: list[str] | None,
    fast_compute: bool = False,
) -> dict[str, object]:
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    if core_client.get_core_mode() == "absent":
        core_client.raise_core_unavailable("原生 CAS 引擎")

    config = load_dl302_config(get_or_create_dl302_setting(db))
    if not str(config.get("cas_root_dir") or "").strip():
        raise bad_request("DL302_CAS_ROOT_DIR_REQUIRED", "请先配置 CAS 文件生成目录")

    account = _resolve_account(account_id, db, require_media_base_path=True, require_enabled=True)
    media_base_paths = _extract_account_media_base_paths(account)
    effective_base_path = _normalize_media_base_path(base_path) or (media_base_paths[0] if media_base_paths else "/")
    base_scope = ",".join(media_base_paths) if media_base_paths else "/"
    if not _is_within_any_base(effective_base_path, media_base_paths or ["/"]):
        raise bad_request(
            "DL302_CAS_BASE_PATH_OUTSIDE_302_PATH",
            f"CAS base_path 不在账号 STRM 扫描路径范围内: base_path={effective_base_path} strm_scan_path={base_scope}",
        )
    input_dir_count = len([x for x in (dir_paths or []) if str(x or "").strip()])
    input_file_count = len([x for x in (file_paths or []) if str(x or "").strip()])

    def _filter_within_base(values: list[str] | None) -> list[str]:
        out: list[str] = []
        for raw in values or []:
            text = str(raw or "").strip()
            if not text:
                continue
            if not text.startswith("/"):
                text = "/" + text.lstrip("/")
            if not _is_within_any_base(text, [effective_base_path]):
                continue
            out.append(text)
        return out

    filtered_dirs = _filter_within_base(dir_paths)
    filtered_files = _filter_within_base(file_paths)

    if (input_dir_count > 0 or input_file_count > 0) and not filtered_dirs and not filtered_files:
        raise bad_request(
            "DL302_CAS_DELTA_OUTSIDE_302_PATH",
            f"增量路径不在账号 STRM 扫描路径范围内: strm_scan_path={base_scope}",
        )

    if len(filtered_files) > 5000:
        raise bad_request("DL302_CAS_DELTA_TOO_LARGE", "增量文件数过大，请改用目录增量或分批提交")

    drive_type_val = str(getattr(account, "drive_type", "") or "")
    account_name_val = str(getattr(account, "name", "") or "")
    # R2-74: 触发 lsdir 缓存刷新与 gRPC 提交前先释放事务，禁止在写事务内做网络 I/O
    try:
        db.commit()
    except Exception:
        db.rollback()

    _ensure_delta_lsdir_cache_ready(
        db,
        account,
        base_path=effective_base_path,
        dir_paths=filtered_dirs,
        file_paths=filtered_files,
        source=f"dl302.cas.delta:{int(account_id)}",
    )

    _ensure_cas_available_for_action("CAS 增量任务提交")
    return core_client.submit_cas_task(
        db,
        account=account,
        base_paths=[effective_base_path],
        cas_root_dir=str(config.get("cas_root_dir") or "").strip(),
        fast_compute=bool(fast_compute),
        dir_paths=filtered_dirs,
        file_paths=filtered_files,
    )


def list_dl302_cas_tasks(account_id: int, db, *, limit: int = 5) -> list[dict[str, object]]:
    account = _resolve_account(account_id, db)
    mode = core_client.get_core_mode()
    if mode == "absent":
        return []
    if mode == "inprocess" and not core_client.is_native_cas_enabled_runtime():
        _require_native_cas_enabled("CAS 任务列表查询")
        return []
    return core_client.list_cas_tasks(
        drive_type=str(getattr(account, "drive_type", "") or ""),
        account=str(getattr(account, "name", "") or ""),
        limit=int(limit or 5),
    )


def get_dl302_cas_task(task_id: str) -> dict[str, object]:
    _ensure_cas_available_for_action("CAS 任务详情查询")
    return core_client.get_cas_task(str(task_id or ""))


def list_dl302_cas_task_items(task_id: str) -> list[dict[str, object]]:
    _ensure_cas_available_for_action("CAS 任务明细查询")
    return core_client.list_cas_task_items(str(task_id or ""))


def pause_dl302_cas_task(task_id: str) -> dict[str, object]:
    _ensure_cas_available_for_action("CAS 任务暂停")
    return core_client.pause_cas_task(str(task_id or ""))


def resume_dl302_cas_task(task_id: str) -> dict[str, object]:
    _ensure_cas_available_for_action("CAS 任务恢复")
    return core_client.resume_cas_task(str(task_id or ""))


def cancel_dl302_cas_task(task_id: str) -> dict[str, object]:
    _ensure_cas_available_for_action("CAS 任务取消")
    return core_client.cancel_cas_task(str(task_id or ""))


def get_dl302_cas_task_summaries_batch(account_ids: list[int], db) -> dict[int, dict[str, object] | None]:
    """单次批量查询所有账号最近一条 CAS 任务摘要，避免 N×RPC 串行瀑布。"""
    clean_ids = sorted({int(aid) for aid in (account_ids or ()) if int(aid or 0) > 0})
    if not clean_ids:
        return {}
    mode = core_client.get_core_mode()
    if mode == "absent":
        return {}
    if mode == "inprocess" and not core_client.is_native_cas_enabled_runtime():
        return {}
    rows = db.execute(
        select(DriveAccount.id, DriveAccount.drive_type, DriveAccount.name).where(DriveAccount.id.in_(clean_ids))
    ).all()
    if not rows:
        return {}
    try:
        tasks = core_client.list_cas_tasks(
            drive_type="",
            account="",
            limit=200,
            latest_per_account=True,
            include_detail=False,
            db=db,
        )
    except Exception as exc:
        logger.debug("批量查询自研 CAS 任务摘要失败 account_ids=%s err=%s", clean_ids, exc)
        return {}

    latest_by_key: dict[tuple[str, str], dict[str, object]] = {}
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        key = (str(task.get("drive_type") or "").strip(), str(task.get("account") or "").strip())
        if not key[0] or not key[1]:
            continue
        prev = latest_by_key.get(key)
        if prev is None or int(task.get("id") or 0) > int(prev.get("id") or 0):
            latest_by_key[key] = task

    out: dict[int, dict[str, object] | None] = {}
    for aid, dtype, aname in rows:
        out[int(aid)] = latest_by_key.get((str(dtype or "").strip(), str(aname or "").strip()))
    return out


def get_dl302_cas_task_summary(account_id: int, db) -> dict[str, object] | None:
    try:
        account = _resolve_account(int(account_id), db)
    except ApiError as exc:
        logger.debug("查询 CAS 任务摘要跳过无效账号 account_id=%s err=%s", account_id, exc)
        return None
    mode = core_client.get_core_mode()
    if mode == "absent":
        return None
    if mode == "inprocess" and not core_client.is_native_cas_enabled_runtime():
        return None
    try:
        tasks = core_client.list_cas_tasks(
            drive_type=str(getattr(account, "drive_type", "") or ""),
            account=str(getattr(account, "name", "") or ""),
            limit=1,
        )
        return tasks[0] if tasks else None
    except Exception as exc:
        logger.debug("查询自研 CAS 任务摘要失败 account_id=%s err=%s", account_id, exc)
        return None


_TERMINAL_CAS_STATUSES = frozenset({"success", "done", "finished", "failed", "cancelled", "canceled"})
_DEFAULT_PURGE_STATUSES = ("failed", "done", "success", "cancelled", "canceled")


def _is_terminal_cas_status(status: object) -> bool:
    return str(status or "").strip().lower() in _TERMINAL_CAS_STATUSES


def _normalize_purge_statuses(statuses: list[str] | None) -> list[str]:
    if statuses is None:
        raw_list = list(_DEFAULT_PURGE_STATUSES)
    else:
        raw_list = [str(s or "").strip().lower() for s in statuses if str(s or "").strip()]
        if not raw_list:
            return []
    out: list[str] = []
    for st in raw_list:
        if not _is_terminal_cas_status(st):
            raise bad_request(
                "DL302_CAS_TASK_NOT_TERMINAL",
                f"状态「{st}」非终态，仅允许清理终态 CAS 任务（success/failed/cancelled），运行中任务请先取消",
            )
        if st not in out:
            out.append(st)
        # 兼容 Go/Python cancelled / canceled 拼写差异
        if st == "cancelled" and "canceled" not in out:
            out.append("canceled")
        elif st == "canceled" and "cancelled" not in out:
            out.append("cancelled")
        elif st == "success" and "done" not in out:
            out.append("done")
        elif st == "done" and "success" not in out:
            out.append("success")
    return out


def _live_cas_task_status(task_id: str) -> str | None:
    """尽力向 Core RPC 查一次实时状态（兼容历史单测钩子）。"""
    try:
        info = get_dl302_cas_task(task_id)
        st = str(info.get("status") or "").strip().lower()
        return st or None
    except ApiError as exc:
        if exc.code == "DL302_CAS_TASK_NOT_FOUND":
            return None
        logger.debug("CAS RPC 查询实时状态失败 task_id=%s err=%s", task_id, exc.code)
        return None
    except Exception as exc:
        logger.debug("CAS RPC 查询实时状态异常 task_id=%s err=%s", task_id, exc)
        return None


def delete_dl302_cas_task(task_id: str, db=None) -> dict[str, object]:
    """清理单条终态 CAS 任务及其明细（仅允许 success/failed/cancelled；经 Core RPC 统一操作）。"""
    _ = db
    clean_id = str(task_id or "").strip()
    if not clean_id:
        raise bad_request("DL302_CAS_INVALID_ARGUMENT", "task_id 不能为空")

    _ensure_cas_available_for_action("CAS 任务删除")
    return core_client.delete_cas_task(clean_id)


def purge_dl302_cas_tasks(
    db=None,
    *,
    account_id: int | None = None,
    statuses: list[str] | None = None,
) -> dict[str, object]:
    """批量清理指定账号（或全部账号）的终态 CAS 任务（默认仅清理终态，经 Core RPC 统一操作）。"""
    _ensure_cas_available_for_action("CAS 任务批量清理")
    normalized_statuses = _normalize_purge_statuses(statuses)
    if statuses is not None and not normalized_statuses:
        return {
            "ok": True,
            "deleted_tasks": 0,
            "deleted_items": 0,
            "task_ids": [],
            "statuses": [],
        }
    drive_type: str | None = None
    account_name: str | None = None
    if account_id is not None:
        if db is not None:
            account = _resolve_account(int(account_id), db)
        else:
            from app.db.session import session_scope

            with session_scope(auto_commit=False) as short_db:
                account = _resolve_account(int(account_id), short_db)
        drive_type = str(getattr(account, "drive_type", "") or "").strip() or None
        account_name = str(getattr(account, "name", "") or "").strip() or None

    return core_client.purge_cas_tasks(
        drive_type=drive_type,
        account=account_name,
        statuses=normalized_statuses,
    )
