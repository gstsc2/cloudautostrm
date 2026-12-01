from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.strm_sync_state import StrmSyncState
from app.services.dl302_settings import (
    DL302_SUPPORTED_DRIVE_TYPES,
    extract_dl302_strm_scan_base_paths,
    get_or_create_dl302_setting,
    inspect_dl302_account_capability,
    load_dl302_config,
    update_dl302_setting,
)


logger = logging.getLogger(__name__)

_VIDEO_EXTS = {
    ".3g2",
    ".3gp",
    ".asf",
    ".mp4",
    ".mkv",
    ".avi",
    ".divx",
    ".f4v",
    ".flv",
    ".m4v",
    ".m2t",
    ".m2ts",
    ".mk3d",
    ".mov",
    ".mp2ts",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogm",
    ".ogv",
    ".qt",
    ".rm",
    ".rmvb",
    ".tp",
    ".trp",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
    ".xvid",
    ".iso"
}
_CAS_EXTS = {".cas"}

_DRIVE_TYPE_ROUTE_MAP = {
    "115": "/dl/115",
    "cloud139": "/dl/139",
    "cloud189": "/dl/189",
    "quark": "/dl/quark",
    "uc": "/dl/uc",
    "guangya": "/dl/guangya",
}

_DL2_DRIVE_TYPE_ROUTE_MAP = {
    "cloud189": "/dl2/189",
    "115": "/dl2/115",
    "cloud139": "/dl2/139",
    "123pan": "/dl2/123",
    "aliyun": "/dl2/aliyun",
    "quark": "/dl2/quark",
    "uc": "/dl2/uc",
    "guangya": "/dl2/guangya",
}


def _strm_cloud189_via_dl2_enabled() -> bool:
    raw = os.getenv("STRM_CLOUD189_VIA_DL2")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(getattr(settings, "strm_cloud189_via_dl2", True))


def _effective_dl2_strm_drives(config_drives: list[str] | tuple[str, ...] | set[str] | None = None) -> set[str]:
    env_raw = os.getenv("STRM_DL2_DRIVES")
    alias = {"189": "cloud189", "139": "cloud139", "123": "123pan", "ali": "aliyun"}
    if env_raw is not None and env_raw.strip() != "":
        txt = env_raw.strip().lower()
        if txt in {"none", "off", "false", "0"}:
            return set()
        if txt in {"all", "*"}:
            return set(_DL2_DRIVE_TYPE_ROUTE_MAP.keys())
        result = set()
        for item in txt.split(","):
            key = alias.get(item.strip(), item.strip())
            if key in _DL2_DRIVE_TYPE_ROUTE_MAP:
                result.add(key)
        return result
    if config_drives is not None:
        result = {alias.get(str(x).strip().lower(), str(x).strip().lower()) for x in config_drives}
        result &= set(_DL2_DRIVE_TYPE_ROUTE_MAP.keys())
        # 尊重显式环境变量 STRM_CLOUD189_VIA_DL2=0 关闭天翼 /dl2
        if not _strm_cloud189_via_dl2_enabled():
            result.discard("cloud189")
        return result
    return {"cloud189"} if _strm_cloud189_via_dl2_enabled() else set()


def _drive_route_for(
    drive_type: str | None,
    *,
    dl2_drives: list[str] | tuple[str, ...] | set[str] | None = None,
) -> str | None:
    """返回驱动对应的 STRM 路由段；已启用自研 /dl2/ 的网盘（189/115/139/123/aliyun）走自研 /dl2/<drive>。"""
    key = str(drive_type or "").strip()
    effective_dl2 = _effective_dl2_strm_drives(dl2_drives)
    if key in effective_dl2 and key in _DL2_DRIVE_TYPE_ROUTE_MAP:
        return _DL2_DRIVE_TYPE_ROUTE_MAP[key]
    return _DRIVE_TYPE_ROUTE_MAP.get(key)

_MANIFEST_PREFIX = ".dl302_strm_manifest_"
_PATH_SEGMENT_SAFE_CHARS = "-._~"


class StrmSource(tuple):
    __slots__ = ()

    @property
    def scan_base_path(self) -> str:
        return str(self[0])

    @property
    def allowed_exts(self) -> set[str] | None:
        value = self[1]
        return value if value is None else set(value)

    @property
    def use_full_path_for_url(self) -> bool:
        return bool(self[2])


def load_effective_strm_config(db: Session, *, mode: str | None = None) -> dict[str, Any]:
    item = get_or_create_dl302_setting(db)
    config = load_dl302_config(item)
    if mode in {"auto", "independent"}:
        config["strm_mode"] = mode
    return config


def ensure_strm_prefix_url(db: Session, request: Request | None = None, *, persist_if_empty: bool = True) -> str | None:
    item = get_or_create_dl302_setting(db)
    config = load_dl302_config(item)
    prefix = str(config.get("strm_prefix_url") or "").strip() or None
    if prefix or not persist_if_empty or request is None:
        return prefix
    derived = derive_request_prefix_url(request)
    if not derived:
        return None
    update_dl302_setting(db, payload={"strm_prefix_url": derived})
    db.flush()
    return derived


def derive_request_prefix_url(request: Request | None) -> str | None:
    if request is None:
        return None
    proto = str(request.headers.get("x-forwarded-proto") or request.url.scheme or "http").strip() or "http"
    host = str(request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc or "").strip()
    if not host:
        return None
    return f"{proto}://{host}".rstrip("/")


def account_supports_strm_302(account: DriveAccount) -> tuple[bool, str | None]:
    """BUG-036: 判断账号是否具备生成可用 302 STRM 的完整凭据（夸克/UC 缺网页 Cookie 不可参与）。"""
    cap = inspect_dl302_account_capability(account)
    return bool(cap.get("supports_302")), (str(cap.get("unsupported_reason")) if cap.get("unsupported_reason") else None)


def _list_active_dl302_accounts(db: Session) -> list[DriveAccount]:
    strm_drive_types = tuple(DL302_SUPPORTED_DRIVE_TYPES) + ("123pan", "aliyun")
    rows = (
        db.execute(
            select(DriveAccount).where(
                DriveAccount.enabled.is_(True),
                DriveAccount.runtime_status == "active",
                DriveAccount.drive_type.in_(strm_drive_types),
            )
        )
        .scalars()
        .all()
    )
    drive_order = {code: idx for idx, code in enumerate(strm_drive_types)}
    return sorted(
        rows,
        key=lambda item: (
            drive_order.get(str(getattr(item, "drive_type", "") or ""), 999),
            0 if bool(getattr(item, "is_default", False)) else 1,
            str(getattr(item, "name", "") or ""),
            int(getattr(item, "id", 0) or 0),
        ),
    )


def list_strm_source_accounts(db: Session) -> list[DriveAccount]:
    return [row for row in _list_active_dl302_accounts(db) if account_supports_strm_302(row)[0]]


def list_strm_cookie_missing_accounts(db: Session) -> list[dict[str, Any]]:
    skipped: list[dict[str, Any]] = []
    for row in _list_active_dl302_accounts(db):
        supported, reason = account_supports_strm_302(row)
        if not supported:
            skipped.append(
                {
                    "account_id": int(getattr(row, "id", 0) or 0),
                    "name": str(getattr(row, "name", "") or ""),
                    "drive_type": str(getattr(row, "drive_type", "") or ""),
                    "reason": reason or "tv_only_no_cookie",
                }
            )
    return skipped


_DEFAULT_STAGING_DIR_NAMES = {"转存目录", "暂存目录", "staging", "临时转存", "待整理"}


def is_staging_path(path: str | None, extra_names: list[str] | tuple[str, ...] | set[str] | None = None) -> bool:
    """F-110 死线②：判断网盘路径是否属于暂存/转存目录（默认 include_staging=False 时不生成 .strm）。"""
    normalized = _normalize_posix_dir(path)
    if not normalized or normalized == "/":
        return False
    names = {n.lower() for n in _DEFAULT_STAGING_DIR_NAMES}
    for extra in extra_names or ():
        s = str(extra or "").strip().strip("/").lower()
        if s:
            names.add(s)
    parts = [seg.strip().lower() for seg in normalized.split("/") if seg.strip()]
    return any(seg in names for seg in parts)


def extract_account_media_base_paths(account: DriveAccount) -> list[str]:
    resolved = extract_dl302_strm_scan_base_paths(account)
    paths: list[str] = []
    seen: set[str] = set()
    for item in resolved:
        path = _normalize_posix_dir(item)
        if not path or path in seen:
            continue
        seen.add(path)
        paths.append(path)
    return paths


def list_account_strm_sources(
    config: dict[str, Any],
    account: DriveAccount,
    *,
    include_staging: bool = False,
) -> list[StrmSource]:
    sources: list[StrmSource] = []
    media_base_paths = extract_account_media_base_paths(account)
    if not media_base_paths:
        return sources
    if not include_staging:
        media_base_paths = [p for p in media_base_paths if not is_staging_path(p)]
        if not media_base_paths:
            return sources
    include_cas_root = bool(config.get("strm_include_cas_root_dir"))
    raw_cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    source_priority = str(config.get("strm_source_priority") or "video_first").strip().lower()
    use_full_media_path_for_url = len(media_base_paths) > 1
    for media_base_path in media_base_paths:
        media_video_source = StrmSource((media_base_path, _VIDEO_EXTS - _CAS_EXTS, use_full_media_path_for_url))
        media_cas_source = StrmSource((media_base_path, _CAS_EXTS, use_full_media_path_for_url))
        if source_priority == "cas_first":
            sources.extend([media_cas_source, media_video_source])
        else:
            sources.extend([media_video_source, media_cas_source])
    if include_cas_root and raw_cas_root_dir:
        normalized_cas_root = _normalize_posix_dir(raw_cas_root_dir)
        cas_source = StrmSource((normalized_cas_root, _CAS_EXTS, True))
        if source_priority == "cas_first":
            sources.insert(0, cas_source)
        else:
            sources.append(cas_source)
    return sources


def list_cached_media_items(
    db: Session,
    account_id: int,
    media_base_path: str,
    *,
    allowed_exts: set[str] | None = None,
    since: datetime | None = None,
) -> list[DriveAccountLsdirCache]:
    base = _normalize_posix_dir(media_base_path)
    stmt = select(DriveAccountLsdirCache).where(
        DriveAccountLsdirCache.account_id == int(account_id),
        DriveAccountLsdirCache.is_dir.is_(False),
    )
    if base != "/":
        stmt = stmt.where(
            (DriveAccountLsdirCache.full_path == base) | (DriveAccountLsdirCache.full_path.like(f"{base}/%"))
        )
    if since is not None:
        since_naive = since.astimezone(timezone.utc).replace(tzinfo=None) if since.tzinfo else since
        stmt = stmt.where(DriveAccountLsdirCache.scanned_at >= since_naive)
    stmt = stmt.order_by(DriveAccountLsdirCache.full_path.asc())
    rows = db.execute(stmt).scalars().all()
    return [row for row in rows if _is_allowed_media_file_path(str(getattr(row, "full_path", "") or ""), allowed_exts)]


def build_auto_strm_tree(
    db: Session,
    accounts: list[DriveAccount],
    prefix_url: str,
    config: dict[str, Any],
    *,
    since: datetime | None = None,
    include_staging: bool = False,
) -> tuple[dict[str, str], int]:
    tree: dict[str, str] = {}
    skipped_accounts = 0
    for account in accounts:
        sources = list_account_strm_sources(config, account, include_staging=include_staging)
        if not sources:
            skipped_accounts += 1
            continue
        for source in sources:
            for row in list_cached_media_items(
                db,
                int(account.id),
                source.scan_base_path,
                allowed_exts=source.allowed_exts,
                since=since,
            ):
                if not include_staging and is_staging_path(str(row.full_path)):
                    continue
                full_path = _normalize_relative_media_path(str(row.full_path))
                relative_path = _to_relative_media_path(full_path, source.scan_base_path)
                output_relative_path = _normalize_strm_output_relative_path(relative_path)
                if not relative_path or not output_relative_path:
                    continue
                output_key = _media_path_to_strm_relative_path(output_relative_path)
                if output_key in tree:
                    continue
                url_path = full_path if source.use_full_path_for_url else relative_path
                tree[output_key] = render_auto_strm_url(prefix_url, url_path)
    return tree, skipped_accounts


def build_independent_strm_tree(
    db: Session,
    accounts: list[DriveAccount],
    prefix_url: str,
    config: dict[str, Any],
    *,
    since: datetime | None = None,
    include_staging: bool = False,
) -> tuple[dict[str, str], int, int]:
    tree: dict[str, str] = {}
    skipped_accounts = 0
    collisions = 0
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    dl2_drives = config.get("dl2_strm_drives")
    for account in accounts:
        sources = list_account_strm_sources(config, account, include_staging=include_staging)
        if not sources:
            skipped_accounts += 1
            continue
        drive_route = _drive_route_for(str(account.drive_type or ""), dl2_drives=dl2_drives)
        if not drive_route:
            skipped_accounts += 1
            continue
        account_dir = _sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
        for source in sources:
            for row in list_cached_media_items(
                db,
                int(account.id),
                source.scan_base_path,
                allowed_exts=source.allowed_exts,
                since=since,
            ):
                if not include_staging and is_staging_path(str(row.full_path)):
                    continue
                full_path = _normalize_relative_media_path(str(row.full_path))
                relative_path = _to_relative_media_path(full_path, source.scan_base_path)
                output_relative_path = _normalize_strm_output_relative_path(relative_path)
                if not relative_path or not output_relative_path:
                    continue
                strm_rel = _media_path_to_strm_relative_path(output_relative_path)
                if layout == "flat":
                    output_key = strm_rel
                    # v2.30.0: flat 布局多账号同名文件按优先级去重（高优先级网盘保留唯一 .strm，跳过低优先级重复项，不再在根目录生成 <账号名>/ 幽灵目录）
                    if output_key in tree:
                        collisions += 1
                        logger.debug(
                            "STRM flat 布局去重跳过低优先级重复项: account=%s drive=%s path=%s",
                            account.name,
                            account.drive_type,
                            strm_rel,
                        )
                        continue
                else:
                    output_key = _join_relative_output(account_dir, strm_rel)
                url_path = full_path if source.use_full_path_for_url else relative_path
                tree[output_key] = render_account_strm_url(
                    prefix_url,
                    str(account.drive_type),
                    str(account.name),
                    url_path,
                    dl2_drives=dl2_drives,
                )
    return tree, skipped_accounts, collisions


def render_auto_strm_url(prefix_url: str, relative_path: str) -> str:
    normalized = _normalize_relative_media_path(relative_path)
    return _render_path_style_strm_url(prefix_url, "/dl/auto", normalized)


def render_account_strm_url(
    prefix_url: str,
    drive_type: str,
    account_name: str,
    relative_path: str,
    *,
    dl2_drives: list[str] | tuple[str, ...] | set[str] | None = None,
) -> str:
    route = _drive_route_for(str(drive_type or ""), dl2_drives=dl2_drives)
    if not route:
        raise ValueError(f"unsupported drive_type: {drive_type}")
    normalized = _normalize_relative_media_path(relative_path)
    _ = account_name
    return _render_path_style_strm_url(prefix_url, route, normalized)


def rebuild_dl302_strm(
    db: Session,
    *,
    request: Request | None = None,
    trigger: str,
    mode: str | None = None,
    persist_prefix_if_empty: bool = True,
    prune_orphans: bool = True,
) -> dict[str, Any]:
    config = load_effective_strm_config(db, mode=mode)
    effective_mode = str(config.get("strm_mode") or "auto")
    root_dir = str(config.get("strm_root_dir") or "/strm")
    prefix_url = ensure_strm_prefix_url(db, request, persist_if_empty=persist_prefix_if_empty) or str(config.get("strm_prefix_url") or "").strip()
    if not prefix_url:
        return {
            "ok": False,
            "mode": effective_mode,
            "strm_root_dir": root_dir,
            "generated_files": 0,
            "total_files": 0,
            "generated_dirs": 0,
            "skipped_accounts": 0,
            "message": "STRM 前缀 URL 为空，已跳过生成",
        }

    from app.services import task_heartbeat
    from app.services.write_gate import write_gate

    with write_gate(
        db,
        task=f"STRM 重建（{effective_mode} / {trigger}）",
        module="dl302_strm",
        action=f"rebuild:{trigger}",
        register_heartbeat=False,
        use_heavy_slot=True,
    ), task_heartbeat.start_task(
        f"strm_rebuild:{trigger}:{effective_mode}",
        kind="strm_rebuild",
        module="dl302_strm",
        action=f"rebuild:{effective_mode}",
        name=f"STRM 重建（{effective_mode} / {trigger}）",
        stage="build_tree",
        timeout_seconds=600.0,
    ) as hb:
        accounts = list_strm_source_accounts(db)
        cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
        collisions = 0
        if effective_mode == "independent":
            tree, path_skipped_accounts, collisions = build_independent_strm_tree(db, accounts, prefix_url, config)
        else:
            effective_mode = "auto"
            tree, path_skipped_accounts = build_auto_strm_tree(db, accounts, prefix_url, config)

        # R2-65: 落盘写 .strm 文件前先提交/释放当前事务，杜绝磁盘 I/O 期间持有 SQLite 写锁
        try:
            db.commit()
        except Exception:
            db.rollback()

        hb.beat("write_files", progress=f"{len(tree)} 文件")
        total_skipped = int(path_skipped_accounts) + len(cookie_missing_accounts)
        stats = _write_strm_files(
            root_dir=root_dir,
            mode=effective_mode,
            tree=tree,
            prune_orphans=bool(prune_orphans),
        )
    reason: str | None = None
    if cookie_missing_accounts and int(stats["generated_files"]) == 0:
        reason = "tv_only_no_cookie"
    missing_names = "、".join(item["name"] for item in cookie_missing_accounts if item.get("name"))
    extra_parts: list[str] = []
    if collisions:
        extra_parts.append(f"collisions={collisions}")
    if cookie_missing_accounts:
        extra_parts.append(f"跳过缺网页 Cookie 账号 {len(cookie_missing_accounts)} 个（{missing_names}，TV 扫码不支持 302 直链）")
    extra_suffix = ("；" + "；".join(extra_parts)) if extra_parts else ""
    result_payload = {
        "ok": True,
        "mode": effective_mode,
        "strm_root_dir": root_dir,
        "generated_files": int(stats["generated_files"]),
        "total_files": int(stats["generated_files"]),
        "generated_dirs": int(stats["generated_dirs"]),
        "added_files": int(stats["added_files"]),
        "updated_files": int(stats["updated_files"]),
        "removed_files": int(stats["removed_files"]),
        "unchanged_files": int(stats["unchanged_files"]),
        "skipped_accounts": total_skipped,
        "collisions": int(collisions),
        "reason": reason,
        "cookie_missing_accounts": cookie_missing_accounts,
        "message": (
            f"STRM 增量生成完成 trigger={trigger} mode={effective_mode} "
            f"total={stats['generated_files']} added={stats['added_files']} "
            f"updated={stats['updated_files']} removed={stats['removed_files']} "
            f"unchanged={stats['unchanged_files']}{extra_suffix}"
        ),
    }
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="dl302_strm",
            action=f"rebuild:{effective_mode}",
            status="success",
            trigger=trigger,
            target_type="strm",
            target_name=root_dir,
            summary=result_payload["message"],
            detail={
                "generated_files": result_payload["generated_files"],
                "added_files": result_payload["added_files"],
                "updated_files": result_payload["updated_files"],
                "removed_files": result_payload["removed_files"],
            },
        )
    except Exception as exc:
        logger.debug("记录 STRM 重建操作日志失败 trigger=%s err=%s", trigger, exc)
    # R2-90: 若本次有新增/更新 .strm，后台异步补齐缺失的本地 NFO 与海报封面，避免 Emby 出现灰占位图
    if int(stats.get("added_files") or 0) > 0 or int(stats.get("updated_files") or 0) > 0:
        try:
            from app.services.media_post.nfo import trigger_async_strm_nfo_backfill

            trigger_async_strm_nfo_backfill(trigger=f"strm:{trigger}")
        except Exception as exc:
            logger.debug("触发 STRM NFO 后台补齐失败 trigger=%s err=%s", trigger, exc)
    # v2.21 R2-136 ③: .strm 写入完成后异步预热 /dl2/ 真 302 缓存（新增/变更优先，缺省补热未缓存项）
    try:
        from app.services.dl2_redirect import prewarm_dl2_urls_async

        changed_urls = list(stats.get("changed_urls") or [])
        changed_set = set(changed_urls)
        all_urls = list(stats.get("all_urls") or [])
        prewarm_urls = changed_urls + [u for u in all_urls if u not in changed_set]
        if prewarm_urls:
            prewarm_dl2_urls_async(prewarm_urls, trigger=f"rebuild:{trigger}")
    except Exception as prewarm_exc:
        logger.debug("dl2 预热触发跳过 rebuild trigger=%s err=%s", trigger, prewarm_exc)
    return result_payload


_auto_strm_rebuild_lock = threading.Lock()


def maybe_auto_generate_dl302_strm(
    db: Session,
    *,
    source: str,
    prune_orphans: bool = True,
) -> dict[str, Any] | None:
    config = load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return None
    if not str(config.get("strm_prefix_url") or "").strip():
        logger.info("dl302 strm auto generation skipped: missing prefix_url source=%s", source)
        return None
    # R2-65: 单实例互斥，避免后台自动重建与手动同步叠加放大写锁竞争
    with _strm_sync_guard_lock:
        if _active_strm_sync_keys:
            logger.info("dl302 strm auto generation skipped: manual sync active source=%s", source)
            return None
    if not _auto_strm_rebuild_lock.acquire(blocking=False):
        logger.info("dl302 strm auto generation skipped: another rebuild running source=%s", source)
        return None
    try:
        from app.services import task_heartbeat

        with task_heartbeat.heavy_write_slot("dl302_strm", f"auto:{source}"), task_heartbeat.start_task(
            f"strm_auto:{source}",
            kind="strm_rebuild",
            module="dl302_strm",
            action=f"auto:{source}",
            name=f"STRM 自动重建 ({source})",
            stage="rebuild",
            timeout_seconds=180.0,
        ):
            res = rebuild_dl302_strm(
                db,
                trigger=source,
                persist_prefix_if_empty=False,
                prune_orphans=bool(prune_orphans),
            )
            try:
                db.commit()
            except Exception:
                db.rollback()
            return res
    finally:
        _auto_strm_rebuild_lock.release()


def cleanup_dl302_strm_outputs(*, root_dir: str, mode: str) -> dict[str, int]:
    root = Path(str(root_dir or "").strip() or "/strm")
    manifest_path = root / f"{_MANIFEST_PREFIX}{_normalize_strm_mode(mode)}.json"
    previous_files = _load_manifest(manifest_path)
    removed_files = 0
    for relative_strm_path in previous_files:
        if _delete_managed_file(root, relative_strm_path):
            removed_files += 1
    try:
        if manifest_path.exists():
            manifest_path.unlink()
    except OSError as exc:
        logger.debug("删除 STRM manifest 失败 path=%s err=%s", manifest_path, exc)
    return {
        "removed_files": removed_files,
    }


def get_dl302_strm_summary(db: Session, *, mode: str | None = None) -> dict[str, Any]:
    config = load_effective_strm_config(db, mode=mode)
    effective_mode = str(config.get("strm_mode") or "auto")
    root_dir = str(config.get("strm_root_dir") or "/strm")
    prefix_url = str(config.get("strm_prefix_url") or "").strip()
    accounts = list_strm_source_accounts(db)
    cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
    path_ready_account_count = sum(1 for account in accounts if list_account_strm_sources(config, account))
    generated_files = _load_manifest(Path(root_dir) / f"{_MANIFEST_PREFIX}{effective_mode}.json")
    generated_dirs = {
        str(Path(relative_path).parent)
        for relative_path in generated_files
        if str(Path(relative_path).parent) not in {"", "."}
    }
    return {
        "enabled": bool(config.get("strm_enabled")),
        "mode": "independent" if effective_mode == "independent" else "auto",
        "prefix_ready": bool(prefix_url),
        "root_exists": Path(root_dir).exists(),
        "source_account_count": len(accounts),
        "path_ready_account_count": path_ready_account_count,
        "path_missing_account_count": max(0, len(accounts) - path_ready_account_count),
        "unsupported_account_count": len(cookie_missing_accounts),
        "cookie_missing_accounts": cookie_missing_accounts,
        "generated_file_count": len(generated_files),
        "generated_dir_count": len(generated_dirs),
    }


def _write_strm_files(
    *,
    root_dir: str,
    mode: str,
    tree: dict[str, str],
    prune_orphans: bool = True,
    merge_manifest: bool = False,
    dry_run: bool = False,
    protected_keys: set[str] | None = None,
    prune_predicate: Any = None,
) -> dict[str, Any]:
    from app.core.net_safety import is_path_within

    root = Path(root_dir).resolve()
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
    manifest_path = root / f"{_MANIFEST_PREFIX}{_normalize_strm_mode(mode)}.json"
    previous_files = set(_load_manifest(manifest_path))

    generated_dirs: set[str] = set()
    current_manifest: list[str] = []
    added_files = 0
    updated_files = 0
    unchanged_files = 0
    changed_urls: list[str] = []
    all_urls: list[str] = []
    for relative_strm_path, url in tree.items():
        clean_parts = [p for p in PurePosixPath(str(relative_strm_path).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        if not clean_parts:
            continue
        safe_rel = str(PurePosixPath(*clean_parts))
        target = (root / Path(*clean_parts)).resolve()
        if not is_path_within(target, root, strict_child=True):
            logger.warning("跳过越界 STRM 路径：%s", relative_strm_path)
            continue
        desired = str(url)
        all_urls.append(desired)
        existing = _read_managed_file(target)
        if existing is not None and existing == desired:
            unchanged_files += 1
        else:
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(desired, encoding="utf-8")
            changed_urls.append(desired)
            if existing is None:
                added_files += 1
            else:
                updated_files += 1
        current_manifest.append(safe_rel)
        parent_rel = str(Path(safe_rel).parent)
        if parent_rel and parent_rel != ".":
            generated_dirs.add(parent_rel)

    # R2-130: 全量 prune 时合并 manifest 与磁盘实际 .strm 文件，防止曾脱管/残留的死链 .strm 漏删
    disk_strm_files: set[str] = set()
    if prune_orphans and not merge_manifest and root.exists():
        try:
            for p in root.rglob("*.strm"):
                if p.is_file():
                    rel_disk = p.relative_to(root).as_posix()
                    if rel_disk and not rel_disk.startswith(".trash/") and "/.trash/" not in rel_disk:
                        disk_strm_files.add(rel_disk)
        except OSError as exc:
            logger.warning("扫描磁盘 .strm 孤儿候选失败 root=%s err=%s", root, exc)

    # D-41: 过滤受保护集合（其他未选中账号的 .strm）与自定义归属谓词，绝不跨账号误删
    protected_set = set(protected_keys or ())
    raw_orphans = sorted((previous_files | disk_strm_files) - set(current_manifest) - protected_set)
    orphan_candidates: list[str] = []
    protected_skipped = 0
    for rel_candidate in raw_orphans:
        if callable(prune_predicate):
            cand_target = (root / Path(rel_candidate)).resolve()
            if not prune_predicate(rel_candidate, cand_target):
                protected_skipped += 1
                continue
        orphan_candidates.append(rel_candidate)

    removed_files = 0
    removed_sidecars = 0
    pruned_paths: list[str] = []
    if prune_orphans and orphan_candidates:
        if not dry_run and manifest_path.exists():
            try:
                ts = datetime.now().strftime("%Y%m%d%H%M%S")
                backup_manifest = root / f"{manifest_path.name}.bak-{ts}"
                backup_manifest.write_text(manifest_path.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                logger.warning("清理孤儿前备份 manifest 失败", exc_info=True)
        for relative_strm_path in orphan_candidates:
            if dry_run:
                removed_files += 1
                pruned_paths.append(relative_strm_path)
            else:
                del_ok, sidecar_cnt = _delete_managed_file_with_stats(root, relative_strm_path)
                if del_ok:
                    removed_files += 1
                    removed_sidecars += sidecar_cnt
                    pruned_paths.append(relative_strm_path)

    if merge_manifest or not prune_orphans:
        final_manifest = sorted(previous_files | set(current_manifest))
    elif protected_set or callable(prune_predicate):
        # D-41: 按账号子集清理时保留其他账号的历史 manifest 条目，仅移除本次真实清理掉的本账号孤儿
        final_manifest = sorted((previous_files - set(pruned_paths)) | set(current_manifest) | protected_set)
    else:
        final_manifest = sorted(set(current_manifest))

    if not dry_run:
        manifest_path.write_text(json.dumps(final_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "generated_files": len(final_manifest),
        "generated_dirs": len(generated_dirs),
        "added_files": added_files,
        "updated_files": updated_files,
        "removed_files": removed_files,
        "removed_sidecars": removed_sidecars,
        "unchanged_files": unchanged_files,
        "skipped_orphans": (0 if prune_orphans else len(orphan_candidates)) + protected_skipped,
        "pruned_paths": pruned_paths[:50],
        "changed_urls": changed_urls,
        "all_urls": all_urls,
    }


# ---------------------------------------------------------------- F-057: .strm 地址前缀审计与原地批量替换

_STRM_BASE_RE = re.compile(r"^(?P<base>https?://[^/\s]+)(?P<rest>/.*)$")


def _normalize_strm_base(raw: str) -> str:
    text = str(raw or "").strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("地址前缀必须是有效的 http://host[:port] 或 https://域名 格式")
    return f"{parsed.scheme}://{parsed.netloc}"


def _iter_safe_strm_files(root: Path):
    from app.core.net_safety import is_path_within

    if not root.exists() or not root.is_dir():
        return
    resolved_root = root.resolve()
    for path in sorted(resolved_root.rglob("*.strm")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            resolved = path.resolve()
        except OSError as exc:
            logger.debug("解析 .strm 路径失败 path=%s err=%s", path, exc)
            continue
        if not is_path_within(resolved, resolved_root, strict_child=True):
            continue
        yield resolved, resolved.relative_to(resolved_root).as_posix()


def audit_strm_prefixes(db: Session, *, root_dir: str | None = None) -> dict[str, Any]:
    """F-057: 扫描磁盘上现有 .strm 文件的首行地址前缀分布并与当前配置比对。"""
    config = load_effective_strm_config(db)
    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    configured_raw = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    configured_base = ""
    if configured_raw:
        try:
            configured_base = _normalize_strm_base(configured_raw)
        except ValueError:
            configured_base = configured_raw

    buckets: dict[str, dict[str, Any]] = {}
    total_files = 0
    invalid_files = 0
    for fpath, rel in _iter_safe_strm_files(eff_root):
        total_files += 1
        try:
            first_line = (fpath.read_text(encoding="utf-8", errors="replace").splitlines() or [""])[0].strip()
        except OSError:
            invalid_files += 1
            continue
        m = _STRM_BASE_RE.match(first_line)
        if not m:
            invalid_files += 1
            continue
        base = m.group("base")
        entry = buckets.setdefault(base, {"base": base, "count": 0, "sample_paths": []})
        entry["count"] += 1
        if len(entry["sample_paths"]) < 3:
            entry["sample_paths"].append(rel)

    entries = sorted(buckets.values(), key=lambda x: (-int(x["count"]), str(x["base"])))
    mismatch = bool(configured_base and any(e["base"] != configured_base for e in entries))
    return {
        "root_dir": str(eff_root),
        "total_files": total_files,
        "invalid_files": invalid_files,
        "entries": entries,
        "configured_prefix": configured_base or configured_raw,
        "mismatch": mismatch,
    }


def rewrite_strm_prefix(
    db: Session,
    *,
    new_prefix: str,
    old_prefix: str | None = None,
    root_dir: str | None = None,
    dry_run: bool = True,
    backup: bool = True,
    apply_to_config: bool = False,
) -> dict[str, Any]:
    """F-057: 原地替换 .strm 首行 scheme://host[:port] 前缀（幂等、不读缓存、不动 manifest）。"""
    new_base = _normalize_strm_base(new_prefix)
    old_base = _normalize_strm_base(old_prefix) if str(old_prefix or "").strip() else None

    config = load_effective_strm_config(db)
    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    if not eff_root.exists() or not eff_root.is_dir():
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "root_dir": str(eff_root),
            "scanned": 0,
            "changed": 0,
            "unchanged": 0,
            "skipped": [],
            "samples": [],
            "backup_path": None,
            "message": f"STRM 目录不存在：{eff_root}",
        }

    planned_changes: list[tuple[Path, str, str, str]] = []
    skipped: list[dict[str, str]] = []
    scanned = 0
    unchanged = 0
    for fpath, rel in _iter_safe_strm_files(eff_root):
        scanned += 1
        try:
            raw_text = fpath.read_text(encoding="utf-8")
        except OSError as exc:
            skipped.append({"path": rel, "reason": f"read_error: {exc}"})
            continue
        if not raw_text.strip():
            skipped.append({"path": rel, "reason": "empty_file"})
            continue
        lines = raw_text.splitlines(keepends=True)
        first = lines[0]
        ending = "\r\n" if first.endswith("\r\n") else ("\n" if first.endswith("\n") else "")
        first_stripped = first.rstrip("\r\n").strip()
        m = _STRM_BASE_RE.match(first_stripped)
        if not m:
            skipped.append({"path": rel, "reason": "invalid_url"})
            continue
        cur_base = m.group("base")
        rest = m.group("rest")
        if old_base and cur_base != old_base:
            unchanged += 1
            continue
        if cur_base == new_base:
            unchanged += 1
            continue
        after_first = f"{new_base}{rest}"
        after_full = after_first + ending + "".join(lines[1:])
        planned_changes.append((fpath, rel, first_stripped, after_first if dry_run else after_full))

    backup_path: str | None = None
    changed = len(planned_changes)
    samples = [
        {"path": rel, "before": before, "after": (after.splitlines()[0] if after else "")}
        for _, rel, before, after in planned_changes[:5]
    ]

    if not dry_run and changed > 0:
        if backup:
            backup_dir = Path(settings.resolved_app_data_dir) / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            zip_file = backup_dir / f"strm-backup-{ts}.zip"
            with zipfile.ZipFile(zip_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fpath, rel, _, _ in planned_changes:
                    zf.write(fpath, arcname=rel)
            backup_path = str(zip_file)

        for fpath, rel, _, new_content in planned_changes:
            try:
                fpath.write_text(new_content, encoding="utf-8")
            except OSError as exc:
                skipped.append({"path": rel, "reason": f"write_error: {exc}"})
                changed -= 1

    if not dry_run and apply_to_config:
        update_dl302_setting(db, payload={"strm_prefix_url": new_base})

    summary = (
        f"{'[预览] ' if dry_run else ''}替换 {changed}/{scanned} 个 .strm 播放地址前缀 → {new_base}"
        + (f"（未变 {unchanged}，跳过 {len(skipped)}）" if unchanged or skipped else "")
    )
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="strm_rewrite",
            action="dry_run" if dry_run else "apply",
            status="success",
            trigger="manual",
            target_type="strm",
            target_name=str(eff_root),
            summary=summary,
            detail={
                "new_prefix": new_base,
                "old_prefix": old_base,
                "scanned": scanned,
                "changed": changed,
                "unchanged": unchanged,
                "skipped_count": len(skipped),
                "backup_path": backup_path,
                "apply_to_config": bool(apply_to_config),
            },
        )
    except Exception:
        logger.warning("写入 strm_rewrite 运行日志失败", exc_info=True)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "root_dir": str(eff_root),
        "new_prefix": new_base,
        "old_prefix": old_base,
        "scanned": scanned,
        "changed": changed,
        "unchanged": unchanged,
        "skipped": skipped[:50],
        "samples": samples,
        "backup_path": backup_path,
        "applied_to_config": bool(not dry_run and apply_to_config),
        "message": summary,
    }


# ---------------------------------------------------------------- F-060: STRM 显式全量/增量同步

_strm_sync_guard_lock = threading.Lock()
_active_strm_sync_keys: set[str] = set()


def _upsert_strm_sync_state(
    db: Session,
    *,
    account_id: int,
    root_dir: str,
    mode: str,
    ok: bool,
    result_payload: dict[str, Any],
    error: str | None = None,
) -> StrmSyncState:
    row = (
        db.execute(
            select(StrmSyncState).where(
                StrmSyncState.account_id == int(account_id),
                StrmSyncState.root_dir == str(root_dir)[:255],
            )
        )
        .scalars()
        .first()
    )
    now = datetime.now(timezone.utc)
    if row is None:
        row = StrmSyncState(account_id=int(account_id), root_dir=str(root_dir)[:255])
        db.add(row)
    row.last_mode = mode
    row.last_result_json = json.dumps(result_payload, ensure_ascii=False, default=str)[:32000]
    row.last_error = str(error)[:2000] if error else None
    if ok:
        if mode == "full":
            row.last_full_at = now
        else:
            row.last_incremental_at = now
    db.flush()
    return row


def get_strm_sync_states(db: Session) -> dict[str, Any]:
    config = load_effective_strm_config(db)
    root_dir = str(config.get("strm_root_dir") or "/strm")
    rows = list(db.execute(select(StrmSyncState).order_by(StrmSyncState.account_id.asc())).scalars().all())
    acc_map = {int(a.id): a.name for a in db.execute(select(DriveAccount)).scalars().all()}
    items: list[dict[str, Any]] = []
    for row in rows:
        parsed: dict[str, Any] = {}
        if row.last_result_json:
            try:
                parsed = json.loads(row.last_result_json)
            except Exception:
                parsed = {}
        items.append(
            {
                "account_id": int(row.account_id),
                "account_name": "全部账号" if int(row.account_id) == 0 else acc_map.get(int(row.account_id), f"账号#{row.account_id}"),
                "root_dir": row.root_dir,
                "last_full_at": row.last_full_at.isoformat() if row.last_full_at else None,
                "last_incremental_at": row.last_incremental_at.isoformat() if row.last_incremental_at else None,
                "last_mode": row.last_mode,
                "last_result": parsed,
                "last_error": row.last_error,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
        )
    return {
        "root_dir": root_dir,
        "running": bool(_active_strm_sync_keys),
        "states": items,
    }


def run_strm_sync(
    db: Session,
    *,
    request: Request | None = None,
    mode: str = "incremental",
    account_ids: list[int] | None = None,
    dry_run: bool = False,
    prune_orphans: bool = False,
    refresh_first: bool = True,
    include_staging: bool = False,
    trigger: str = "manual",
) -> dict[str, Any]:
    """F-060: 显式全量同步（full，默认不删孤儿）与增量同步（incremental，合并 manifest 绝不删）。"""
    sync_mode = "full" if str(mode or "").strip().lower() == "full" else "incremental"
    effective_prune = bool(prune_orphans) if sync_mode == "full" else False
    started_mono = time.monotonic()

    config = load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "strm_disabled",
            "message": "STRM 未启用，请先开启「开启生成 STRM」并保存",
        }
    root_dir = str(config.get("strm_root_dir") or "/strm")
    prefix_url = ensure_strm_prefix_url(db, request, persist_if_empty=True) or str(config.get("strm_prefix_url") or "").strip()
    if not prefix_url:
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_prefix_url",
            "message": "STRM 前缀 URL 为空，无法同步",
        }

    lock_key = f"{root_dir}:{','.join(str(i) for i in sorted(account_ids or [0]))}"
    with _strm_sync_guard_lock:
        if lock_key in _active_strm_sync_keys or f"{root_dir}:0" in _active_strm_sync_keys:
            return {
                "ok": False,
                "mode": sync_mode,
                "reason": "sync_already_running",
                "message": "已有 STRM 同步任务正在运行，请稍后再试",
            }
        _active_strm_sync_keys.add(lock_key)

    try:
        from app.services import task_heartbeat
        from app.services.write_gate import write_gate

        label = "全量同步" if sync_mode == "full" else "增量同步"
        with task_heartbeat.start_task(
            f"strm_sync:{sync_mode}:{lock_key}",
            kind="strm_sync",
            module="strm_sync",
            action=sync_mode,
            name=f"STRM {label}",
            stage="refresh_cache" if refresh_first else "build_tree",
            timeout_seconds=600.0,
        ) as hb:
            all_accounts = list_strm_source_accounts(db)
            if account_ids:
                id_set = {int(i) for i in account_ids}
                accounts = [a for a in all_accounts if int(a.id) in id_set]
            else:
                accounts = all_accounts

            # R2-21 防撞锁：在刷新缓存（可能另开 SessionLocal）之前提交当前事务
            try:
                db.commit()
            except Exception:
                db.rollback()

            from app.services.drive_account_lsdir_scan import scan_is_complete

            scanned_dirs = 0
            scanned_files = 0
            refresh_failed_dirs = 0
            cache_refreshed = False
            refresh_errors: list[str] = []
            scan_incomplete = False
            prune_downgraded_reason: str | None = None

            if refresh_first and accounts:
                from app.services.drive_account_lsdir_scan import (
                    extract_dl302_cache_base_paths,
                    extract_dl302_static_cache_base_path,
                    refresh_drive_account_lsdir_paths,
                )

                for idx_acc, acc in enumerate(accounts, start=1):
                    hb.beat(f"refresh:{acc.name}", progress=f"{idx_acc}/{len(accounts)} 账号")
                    refresh_roots = extract_dl302_cache_base_paths(acc)
                    if not refresh_roots:
                        fallback_root = extract_dl302_static_cache_base_path(acc) or "/"
                        refresh_roots = [fallback_root]
                    for r_idx, savepath in enumerate(refresh_roots):
                        try:
                            st = refresh_drive_account_lsdir_paths(
                                int(acc.id),
                                savepath=savepath,
                                relative_dir_paths=None,
                                source=f"strm_sync.{sync_mode}",
                                recursive_savepath=True,
                                allow_static_path_rescan=True,
                                include_static_base=(sync_mode == "full" and r_idx == 0),
                                wait_if_busy=True,
                                max_wait_seconds=60.0,
                                trigger_strm=False,
                            )
                            scanned_dirs += int(getattr(st, "scanned_dirs", 0) or 0)
                            scanned_files += int(getattr(st, "cached_items", 0) or 0)
                            fd = int(getattr(st, "failed_dirs", 0) or 0)
                            if fd > 0:
                                refresh_failed_dirs += fd
                                refresh_errors.append(f"{acc.name}({savepath}): {fd} 个子目录刷新失败已跳过")
                            if not scan_is_complete(st, account_id=int(acc.id), drive_type=str(acc.drive_type or "")):
                                scan_incomplete = True
                            cache_refreshed = True
                        except Exception as exc:
                            scan_incomplete = True
                            refresh_errors.append(f"{acc.name}({savepath}): {exc}")

                # R2-130: 刷新由独立 SessionLocal 提交，此处立即 expire_all() 确保当前事务读到最新差集回收后的缓存
                db.expire_all()

                if refresh_errors and scanned_dirs == 0:
                    err_text = "；".join(refresh_errors[:3])
                    duration_ms = int((time.monotonic() - started_mono) * 1000)
                    fail_payload = {
                        "ok": False,
                        "mode": sync_mode,
                        "dry_run": bool(dry_run),
                        "reason": "cache_refresh_failed",
                        "scanned_dirs": 0,
                        "scanned_files": 0,
                        "candidates": 0,
                        "added": 0,
                        "updated": 0,
                        "unchanged": 0,
                        "pruned": 0,
                        "skipped": [{"path": "", "reason": err_text}],
                        "duration_ms": duration_ms,
                        "cache_refreshed": False,
                        "message": f"STRM {sync_mode} 同步失败（前置缓存刷新异常）：{err_text}",
                    }
                    _upsert_strm_sync_state(
                        db,
                        account_id=0,
                        root_dir=root_dir,
                        mode=sync_mode,
                        ok=False,
                        result_payload=fail_payload,
                        error=err_text,
                    )
                    try:
                        from app.services import operation_logs

                        operation_logs.write_operation_log(
                            db,
                            module="strm_sync",
                            action=sync_mode,
                            status="failed",
                            trigger=trigger,
                            target_type="strm",
                            target_name=root_dir,
                            summary=fail_payload["message"],
                            error_message=err_text,
                            duration_ms=duration_ms,
                        )
                    except Exception as exc:
                        logger.debug("写入 STRM 同步失败操作日志异常 err=%s", exc)
                    return fail_payload

                if not scan_is_complete(refresh_errors=refresh_errors) or refresh_failed_dirs > 0:
                    scan_incomplete = True

            # D-25: 分支外统一校验扫描完整性 —— 未刷新缓存或存在半截扫描时强制禁删孤儿（只增不删），绝不误删存量 STRM
            if effective_prune:
                if not refresh_first and sync_mode == "full":
                    effective_prune = False
                    prune_downgraded_reason = "stale_cache_without_refresh"
                    logger.warning(
                        "STRM full sync 未执行前置刷新（refresh_first=False），强制关闭 prune_orphans 保护存量 STRM"
                    )
                elif scan_incomplete or any(
                    not scan_is_complete(account_id=int(acc.id), drive_type=str(acc.drive_type or ""))
                    for acc in accounts
                ):
                    effective_prune = False
                    prune_downgraded_reason = "partial_refresh_incomplete"
                    logger.warning(
                        "STRM full sync 检测到前置扫盘未完全成功（errors=%d, failed_dirs=%d），强制关闭 prune_orphans 保护存量 STRM",
                        len(refresh_errors),
                        refresh_failed_dirs,
                    )

            hb.beat("build_tree", progress=f"已扫 {scanned_dirs} 目录")
            # 增量模式读取上次增量游标（若尚未做过增量或未传 refresh_first 则取全量候选并 merge manifest，绝不删）
            since_dt: datetime | None = None
            if sync_mode == "incremental":
                state_row = (
                    db.execute(
                        select(StrmSyncState).where(
                            StrmSyncState.account_id == 0,
                            StrmSyncState.root_dir == str(root_dir)[:255],
                        )
                    )
                    .scalars()
                    .first()
                )
                if state_row is not None and state_row.last_incremental_at is not None:
                    since_dt = state_row.last_incremental_at

            effective_mode = str(config.get("strm_mode") or "auto")
            if effective_mode == "independent":
                tree, _, _ = build_independent_strm_tree(
                    db, accounts, prefix_url, config, since=since_dt, include_staging=bool(include_staging)
                )
            else:
                effective_mode = "auto"
                tree, _ = build_auto_strm_tree(
                    db, accounts, prefix_url, config, since=since_dt, include_staging=bool(include_staging)
                )

            # D-41: 当按 account_ids 子集同步时，严格隔离 prune 范围，绝不误删其他账号的 .strm
            selected_id_set = {int(a.id) for a in accounts}
            all_id_set = {int(a.id) for a in all_accounts}
            is_account_subset = bool(account_ids) and (selected_id_set != all_id_set)
            protected_keys: set[str] | None = None
            prune_predicate = None
            if is_account_subset:
                other_accounts = [a for a in all_accounts if int(a.id) not in selected_id_set]
                if effective_mode == "independent":
                    other_tree, _, _ = build_independent_strm_tree(
                        db, other_accounts, prefix_url, config, since=None, include_staging=bool(include_staging)
                    )
                else:
                    other_tree, _ = build_auto_strm_tree(
                        db, other_accounts, prefix_url, config, since=None, include_staging=bool(include_staging)
                    )
                protected_keys = {
                    str(PurePosixPath(*[p for p in PurePosixPath(str(k).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]))
                    for k in other_tree.keys()
                }
                if effective_prune:
                    layout = str(config.get("strm_layout") or "account").strip().lower()
                    dl2_drives = config.get("dl2_strm_drives")
                    if effective_mode != "independent":
                        effective_prune = False
                        prune_downgraded_reason = "account_subset_auto_mode"
                        logger.warning(
                            "STRM full sync 按账号子集过滤且处于 auto 模式，无法按账号区分孤儿，已关闭 prune_orphans 保护存量 STRM"
                        )
                    elif layout == "account":
                        allowed_dirs = {
                            _sanitize_path_segment(str(a.name or "").strip() or f"account-{a.id}")
                            for a in accounts
                        }

                        def _account_dir_predicate(rel_path: str, _target: Path, _dirs: set[str] = allowed_dirs) -> bool:
                            top = str(rel_path or "").split("/", 1)[0]
                            return bool(top and top in _dirs)

                        prune_predicate = _account_dir_predicate
                    else:
                        selected_routes = {
                            r
                            for a in accounts
                            for r in (_drive_route_for(str(a.drive_type or ""), dl2_drives=dl2_drives),)
                            if r
                        }
                        other_routes = {
                            r
                            for a in other_accounts
                            for r in (_drive_route_for(str(a.drive_type or ""), dl2_drives=dl2_drives),)
                            if r
                        }
                        exclusive_routes = selected_routes - other_routes
                        if not exclusive_routes:
                            effective_prune = False
                            prune_downgraded_reason = "account_subset_shared_drive_flat"
                            logger.warning(
                                "STRM full sync 按账号子集过滤且同类型网盘存在未选中账号（flat 布局无法区分归属），已关闭 prune_orphans 保护存量 STRM"
                            )
                        else:
                            route_markers = tuple(f"{r.rstrip('/')}/" for r in exclusive_routes)

                            def _flat_route_predicate(_rel_path: str, target: Path, _markers: tuple[str, ...] = route_markers) -> bool:
                                content = _read_managed_file(target)
                                if not content:
                                    return False
                                parsed_path = urlparse(content.strip()).path
                                return any(parsed_path.startswith(m) for m in _markers)

                            prune_predicate = _flat_route_predicate

            hb.beat("write_files", progress=f"{len(tree)} 文件")
            with write_gate(
                db,
                task=f"STRM {label}",
                module="strm_sync",
                action=sync_mode,
                register_heartbeat=False,
                use_heavy_slot=True,
            ):
                stats = _write_strm_files(
                    root_dir=root_dir,
                    mode=effective_mode,
                    tree=tree,
                    prune_orphans=effective_prune,
                    merge_manifest=(sync_mode == "incremental"),
                    dry_run=bool(dry_run),
                    protected_keys=protected_keys,
                    prune_predicate=prune_predicate,
                )
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            orphan_note = (
                f"，本次未刷新缓存已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
                if prune_downgraded_reason == "stale_cache_without_refresh"
                else (
                    f"，按账号过滤模式已保护其他账号不删（保留 {stats['skipped_orphans']} 个旧 .strm，如需全盘清理请不传 account_ids）"
                    if prune_downgraded_reason in {"account_subset_auto_mode", "account_subset_shared_drive_flat"}
                    else (
                        f"，前置扫盘未完全成功已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
                        if prune_downgraded_reason
                        else (
                            f"，已跳过 {stats['skipped_orphans']} 个源端不存在的旧 .strm（未删除）"
                            if (sync_mode == "full" and not effective_prune and stats.get("skipped_orphans", 0) > 0)
                            else (f"，清理孤儿 {stats['removed_files']} 个" if stats.get("removed_files", 0) > 0 else "")
                        )
                    )
                )
            )
            msg = (
                f"{'[预览] ' if dry_run else ''}STRM {label}完成：候选 {len(tree)}，新增 {stats['added_files']}，"
                f"更新 {stats['updated_files']}，未变 {stats['unchanged_files']}，总计 {stats['generated_files']}{orphan_note}"
            )
            result = {
                "ok": True,
                "mode": sync_mode,
                "strm_mode": effective_mode,
                "dry_run": bool(dry_run),
                "prune_orphans": effective_prune,
                "prune_downgraded_reason": prune_downgraded_reason,
                "root_dir": root_dir,
                "scanned_dirs": scanned_dirs,
                "scanned_files": scanned_files,
                "candidates": len(tree),
                "added": int(stats["added_files"]),
                "updated": int(stats["updated_files"]),
                "unchanged": int(stats["unchanged_files"]),
                "pruned": int(stats["removed_files"]),
                "pruned_sidecars": int(stats.get("removed_sidecars", 0)),
                "skipped_orphans": int(stats.get("skipped_orphans", 0)),
                "pruned_paths": stats.get("pruned_paths", []),
                "total_files": int(stats["generated_files"]),
                "skipped": [{"path": "", "reason": err} for err in refresh_errors],
                "duration_ms": duration_ms,
                "cache_refreshed": cache_refreshed,
                "message": msg,
            }
            if not dry_run:
                _upsert_strm_sync_state(
                    db,
                    account_id=0,
                    root_dir=root_dir,
                    mode=sync_mode,
                    ok=True,
                    result_payload=result,
                )
                for acc in accounts:
                    _upsert_strm_sync_state(
                        db,
                        account_id=int(acc.id),
                        root_dir=root_dir,
                        mode=sync_mode,
                        ok=True,
                        result_payload={
                            "mode": sync_mode,
                            "added": result["added"],
                            "updated": result["updated"],
                            "total_files": result["total_files"],
                        },
                    )
                # v2.21 R2-136 ③: strm sync 完成后异步预热 /dl2/ 真 302 缓存
                try:
                    from app.services.dl2_redirect import prewarm_dl2_urls_async

                    changed_urls = list(stats.get("changed_urls") or [])
                    changed_set = set(changed_urls)
                    all_urls = list(stats.get("all_urls") or [])
                    prewarm_urls = changed_urls + [u for u in all_urls if u not in changed_set]
                    if prewarm_urls:
                        prewarm_dl2_urls_async(prewarm_urls, trigger=f"sync:{sync_mode}")
                except Exception as prewarm_exc:
                    logger.debug("dl2 预热触发跳过 sync mode=%s err=%s", sync_mode, prewarm_exc)
            try:
                from app.services import operation_logs

                operation_logs.write_operation_log(
                    db,
                    module="strm_sync",
                    action=sync_mode,
                    status="success",
                    trigger=trigger,
                    target_type="strm",
                    target_name=root_dir,
                    summary=msg,
                    detail={
                        "mode": sync_mode,
                        "dry_run": bool(dry_run),
                        "prune_orphans": effective_prune,
                        "candidates": len(tree),
                        "added": result["added"],
                        "updated": result["updated"],
                        "unchanged": result["unchanged"],
                        "pruned": result["pruned"],
                        "total_files": result["total_files"],
                    },
                    duration_ms=duration_ms,
                )
            except Exception:
                logger.warning("写入 strm_sync 运行日志失败", exc_info=True)
            return result
    finally:
        with _strm_sync_guard_lock:
            _active_strm_sync_keys.discard(lock_key)


def _load_account_config(account: DriveAccount) -> dict[str, Any]:
    raw = getattr(account, "config_json", None)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.debug("解析账号 config_json 失败 account_id=%s err=%s", getattr(account, "id", None), exc)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _normalize_posix_dir(value: str) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    parts = [seg for seg in raw.split("/") if seg and seg not in (".", "..")]
    if not parts:
        return "/"
    return "/" + "/".join(parts)


def _normalize_relative_media_path(value: str) -> str:
    text = _normalize_posix_dir(value)
    return text if text.startswith("/") else f"/{text}"


def _render_path_style_strm_url(prefix_url: str, route: str, relative_path: str) -> str:
    encoded_path = _encode_relative_media_path(relative_path)
    return f"{prefix_url.rstrip('/')}{route}{encoded_path}"


def _encode_relative_media_path(value: str) -> str:
    normalized = _normalize_relative_media_path(value)
    return "/".join(_encode_path_segment(segment) for segment in normalized.split("/"))


def _encode_path_segment(segment: str) -> str:
    out: list[str] = []
    for char in str(segment or ""):
        if char.isascii() and (not char.isalnum() and char not in _PATH_SEGMENT_SAFE_CHARS):
            out.append(quote(char, safe=""))
        else:
            out.append(char)
    return "".join(out)


def _to_relative_media_path(full_path: str, media_base_path: str) -> str | None:
    full = _normalize_posix_dir(full_path)
    base = _normalize_posix_dir(media_base_path)
    if base == "/":
        return full
    if full == base:
        return "/"
    if not full.startswith(base + "/"):
        return None
    suffix = full[len(base) :]
    return _normalize_relative_media_path(suffix)


def _is_allowed_media_file_path(path: str, allowed_exts: set[str] | None = None) -> bool:
    suffix = Path(str(path or "")).suffix.lower()
    return suffix in (allowed_exts or (_VIDEO_EXTS | _CAS_EXTS))


def _join_relative_output(prefix: str, relative_media_path: str) -> str:
    normalized = _normalize_relative_media_path(relative_media_path).lstrip("/")
    return str(PurePosixPath(prefix) / normalized)


def _sanitize_path_segment(value: str) -> str:
    text = str(value or "").strip()
    if not text or text in (".", ".."):
        return "unknown"
    return text.replace("/", "_").replace("\\", "_").replace("..", "_")


def _normalize_strm_output_relative_path(relative_media_path: str | None) -> str | None:
    normalized = _normalize_relative_media_path(relative_media_path or "")
    if not normalized:
        return None
    path = PurePosixPath(normalized)
    name = path.name
    if name.lower().endswith(".cas"):
        name = name[:-4]
    if not name:
        return str(path.parent) if str(path.parent) not in {"", "."} else "/"
    parent = str(path.parent)
    if parent in {"", "."}:
        return f"/{name}"
    return str(PurePosixPath(parent) / name)


def _media_path_to_strm_relative_path(relative_media_path: str) -> str:
    normalized = str(relative_media_path or "").strip().lstrip("/")
    if not normalized:
        return "index.strm"
    posix_path = PurePosixPath(normalized)
    parent = posix_path.parent
    suffix = posix_path.suffix.lower()
    stem = posix_path.stem if suffix in _VIDEO_EXTS else posix_path.name
    filename = f"{stem}.strm"
    if str(parent) in {"", "."}:
        return filename
    return str(parent / filename)


def _load_manifest(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("读取 STRM manifest 失败 path=%s err=%s", path, exc)
        return []
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _normalize_strm_mode(mode: str | None) -> str:
    return "independent" if str(mode or "").strip() == "independent" else "auto"


def _read_managed_file(target: Path) -> str | None:
    try:
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8")
    except OSError as exc:
        logger.debug("读取 STRM 文件失败 path=%s err=%s", target, exc)
        return None


_SIDECAR_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_STRM_DIR_SIDECAR_NAMES = {
    "tvshow.nfo",
    "season.nfo",
    "movie.nfo",
    *(
        f"{stem}{ext}"
        for stem in (
            "poster",
            "fanart",
            "backdrop",
            "banner",
            "landscape",
            "clearlogo",
            "clearart",
            "logo",
            "thumb",
            "disc",
            "folder",
        )
        for ext in _SIDECAR_IMAGE_EXTS
    ),
}
_SIDECAR_ARTWORK_RE = re.compile(
    r"^(?:season(?:\d+|-specials)-(?:poster|banner|thumb|fanart)|.+-(?:thumb|poster|fanart|backdrop|banner|landscape|clearlogo|clearart|logo))\.(?:jpe?g|png|webp)$",
    re.IGNORECASE,
)


def _is_orphan_strm_sidecar_file(path: Path) -> bool:
    """D-42: 识别 Emby/Jellyfin 刮削生成的孤儿元数据与图片 sidecar（不含视频与 .strm）。"""
    if not path.is_file() or path.is_symlink():
        return False
    low = path.name.lower()
    if low in _STRM_DIR_SIDECAR_NAMES or low.endswith("-mediainfo.json") or low.endswith(".nfo"):
        return True
    return bool(_SIDECAR_ARTWORK_RE.match(low))


def _delete_managed_file_with_stats(root: Path, relative_strm_path: str) -> tuple[bool, int]:
    """R2-72 / D-42: 删除孤儿 .strm 时联动清理同名 sidecar（.nfo / -mediainfo.json / -thumb/-poster/-fanart 图片），并在目录无有效媒体仅剩 sidecar 时一并清空空目录。"""
    from app.core.net_safety import is_path_within

    resolved_root = root.resolve()
    target = (resolved_root / Path(str(relative_strm_path or "").strip())).resolve()
    if not is_path_within(target, resolved_root, strict_child=True):
        return False, 0
    try:
        if target.exists():
            target.unlink()
            deleted = True
        else:
            deleted = False
    except OSError as exc:
        logger.debug("删除 STRM 文件失败 path=%s err=%s", target, exc)
        return False, 0

    removed_sidecars = 0
    # 同目录联动清理同名 <stem>-mediainfo.json / <stem>.nfo / <stem>-thumb.jpg / <stem>-poster.jpg / <stem>-fanart.jpg / <stem>.jpg
    stem = target.stem
    if stem:
        same_stem_candidates = [
            target.with_name(f"{stem}-mediainfo.json"),
            target.with_name(f"{stem}.nfo"),
        ]
        for suffix in ("-thumb", "-poster", "-fanart", "-backdrop", ""):
            for ext in _SIDECAR_IMAGE_EXTS:
                same_stem_candidates.append(target.with_name(f"{stem}{suffix}{ext}"))
        for sidecar in same_stem_candidates:
            try:
                if sidecar.exists() and sidecar.is_file() and not sidecar.is_symlink():
                    if is_path_within(sidecar.resolve(), resolved_root, strict_child=True):
                        sidecar.unlink()
                        removed_sidecars += 1
            except OSError as exc:
                logger.debug("清理 STRM 同名 sidecar 失败 path=%s err=%s", sidecar, exc)

    current = target.parent
    while current != resolved_root and current.exists() and is_path_within(current, resolved_root, strict_child=True):
        try:
            children = list(current.iterdir())
        except OSError as exc:
            logger.debug("列举 STRM 目录失败 path=%s err=%s", current, exc)
            break
        # 若目录内无子目录、无 .strm，且仅剩 tvshow.nfo / season.nfo / poster.jpg / fanart.jpg / *-thumb.jpg 等 sidecar，则一并清理
        if children and all(_is_orphan_strm_sidecar_file(ch) for ch in children):
            for ch in children:
                try:
                    ch.unlink()
                    removed_sidecars += 1
                except OSError as exc:
                    logger.debug("清理孤立 STRM sidecar 失败 path=%s err=%s", ch, exc)
        try:
            current.rmdir()
        except OSError as exc:
            logger.debug("清理空 STRM 目录跳过 path=%s err=%s", current, exc)
            break
        current = current.parent
    return deleted, removed_sidecars


def _delete_managed_file(root: Path, relative_strm_path: str) -> bool:
    deleted, _ = _delete_managed_file_with_stats(root, relative_strm_path)
    return deleted


def reconcile_orphan_strm_files(
    db: Session,
    *,
    dry_run: bool = False,
    trigger: str = "manual",
) -> dict[str, Any]:
    """R2-52: 轻量孤儿 .strm 对账——比对缓存清单与磁盘 .strm，孤儿移入 .trash/ 而非硬删。"""
    import shutil

    from app.core.net_safety import is_path_within

    config = load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "reason": "strm_disabled",
            "expected_count": 0,
            "disk_count": 0,
            "orphan_count": 0,
            "trashed_count": 0,
            "orphans": [],
            "message": "STRM 未启用，跳过对账",
        }

    root_dir = str(config.get("strm_root_dir") or "/strm")
    root = Path(root_dir).resolve()
    if not root.exists() or not root.is_dir():
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "expected_count": 0,
            "disk_count": 0,
            "orphan_count": 0,
            "trashed_count": 0,
            "orphans": [],
            "message": "STRM 目录不存在，无需对账",
        }

    effective_mode = str(config.get("strm_mode") or "auto")
    prefix_url = str(config.get("strm_prefix_url") or "http://127.0.0.1").strip()
    accounts = list_strm_source_accounts(db)
    if effective_mode == "independent":
        tree, _, _ = build_independent_strm_tree(db, accounts, prefix_url, config)
    else:
        tree, _ = build_auto_strm_tree(db, accounts, prefix_url, config)
    expected_set = {
        str(PurePosixPath(*[p for p in PurePosixPath(str(k).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]))
        for k in tree.keys()
    }

    disk_files: list[tuple[Path, str]] = []
    for abs_path, rel_posix in _iter_safe_strm_files(root):
        if rel_posix.startswith(".trash/") or "/.trash/" in rel_posix:
            continue
        disk_files.append((abs_path, rel_posix))

    orphans: list[str] = []
    trashed_count = 0
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    trash_base = root / ".trash" / ts
    for abs_path, rel_posix in disk_files:
        if rel_posix in expected_set:
            continue
        orphans.append(rel_posix)
        if not dry_run:
            dst = (trash_base / Path(rel_posix)).resolve()
            if is_path_within(dst, trash_base.resolve(), strict_child=True):
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(abs_path), str(dst))
                    trashed_count += 1
                    cur = abs_path.parent
                    while cur != root and cur.exists():
                        try:
                            children = list(cur.iterdir())
                            if children and all(_is_orphan_strm_sidecar_file(ch) for ch in children):
                                for ch in children:
                                    try:
                                        ch.unlink()
                                    except OSError as exc_sc:
                                        logger.debug("清理孤儿 STRM 空目录 sidecar 跳过 path=%s err=%s", ch, exc_sc)
                            cur.rmdir()
                        except OSError as exc:
                            logger.debug("移除孤儿 STRM 空父目录跳过 path=%s err=%s", cur, exc)
                            break
                        cur = cur.parent
                except OSError:
                    logger.warning("移动孤儿 STRM 至回收区失败：%s", rel_posix, exc_info=True)

    summary = (
        f"{'[预览] ' if dry_run else ''}STRM 孤儿对账完成：缓存应有 {len(expected_set)}，磁盘 {len(disk_files)}，"
        f"孤儿 {len(orphans)}，已移入 .trash/ {trashed_count}"
    )
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="strm_reconcile",
            action="dry_run" if dry_run else "reconcile",
            status="success",
            trigger=trigger,
            target_type="strm",
            target_name=str(root),
            summary=summary,
            detail={
                "expected_count": len(expected_set),
                "disk_count": len(disk_files),
                "orphan_count": len(orphans),
                "trashed_count": trashed_count,
                "sample_orphans": orphans[:30],
            },
        )
    except Exception:
        logger.warning("写入 strm_reconcile 运行日志失败", exc_info=True)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "expected_count": len(expected_set),
        "disk_count": len(disk_files),
        "orphan_count": len(orphans),
        "trashed_count": trashed_count,
        "orphans": orphans[:100],
        "trash_dir": str(trash_base) if trashed_count > 0 else None,
        "message": summary,
    }
