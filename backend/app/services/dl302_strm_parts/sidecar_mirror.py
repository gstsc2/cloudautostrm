"""v2.50.0 (Phase 3 Hardened): STRM 伴随元数据（外挂字幕 / NFO / 海报）限速去重镜像引擎。

安全与工程加固要点：
1. 默认关闭（由 `DL302Setting.StrmMirrorSidecars` 控制），零额外网盘风控；
2. 严格三段式短会话（选候选即关库 → 无长事务流式下载 → 短会话记审计），绝不持长 SQLite/MySQL 会话跨 20m 下载；
3. 下载强制 `allow_redirects=False` 手动最多 5 跳重定向 + 每跳 `validate_outbound_url` + 跨 origin 自动剥离敏感头（Cookie/Authorization/Referer）+ 接入 `build_proxies("drive_api")`（彻底根治 B-07 SSRF 与 Cookie 泄露）；
4. 独立单飞后台执行器（`_SIDECAR_MIRROR_EXECUTOR`，不与 `_STRM_SYNC_EXECUTOR` 争抢线程），唯一 `.{name}.{pid}.{tid}.{rand}.part` 原子落盘，支持进度实时查询与优雅停机；
5. 严格传入 `strict_account_id` + `PRIORITY_BACKGROUND`，按账号前置校验 `account_health_gatekeeper` 冷却期并遇限流/风控早停；
6. 转义 SQL `LIKE` 通配符、支持 `"."` 根目录匹配、过滤 `/_回收` 与暂存目录、0 字节远端文件去重、`ok` 严格反映 `failed_files == 0`。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import urljoin

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within, is_same_origin, validate_outbound_url, validate_strm_root_path
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl2_redirect_parts.primitives import DL2_DRIVE_TYPE_TO_KEY
from app.services.dl302_settings import (
    extract_dl302_strm_output_subdir,
    get_or_create_dl302_setting,
    load_dl302_config,
)

logger = logging.getLogger(__name__)

SUBTITLE_EXTS: frozenset[str] = frozenset({".ass", ".ssa", ".srt", ".vtt", ".sub", ".idx", ".sup", ".lrc"})
NFO_EXTS: frozenset[str] = frozenset({".nfo"})
ARTWORK_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tbn"})
ALL_SIDECAR_EXTS: frozenset[str] = SUBTITLE_EXTS | NFO_EXTS | ARTWORK_EXTS

_STANDARD_ARTWORK_STEMS: frozenset[str] = frozenset(
    {
        "poster",
        "fanart",
        "backdrop",
        "folder",
        "banner",
        "clearlogo",
        "clearart",
        "landscape",
        "thumb",
        "disc",
        "logo",
        "cover",
        "movie",
        "show",
    }
)
_STANDARD_ARTWORK_SUFFIX_RE = re.compile(
    r"(?:^season\d{1,2}[-_.a-z0-9]*$|[._-](?:poster|fanart|backdrop|banner|clearlogo|clearart|landscape|thumb|disc|logo|cover)$)",
    re.IGNORECASE,
)

DEFAULT_MAX_SIDECAR_BYTES = 20 * 1024 * 1024  # 20 MiB 硬上限，绝不拉取视频文件
DEFAULT_MAX_FILES_PER_RUN = 200
DEFAULT_PACE_SECONDS = 0.6
_MAX_REDIRECT_HOPS = 5
_BATCH_SIZE = 2000
_SENSITIVE_CROSS_ORIGIN_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization", "referer"})

_MIRROR_LOCK = threading.Lock()
_MIRROR_RUNNING = False
_MIRROR_PENDING = False
_MIRROR_PENDING_DIRS: set[str] | None = set()  # None 表示挂起全库扫描；set 表示局部目录合并集
_MIRROR_PENDING_REFRESH_DIRS: set[str] = set()
_MIRROR_PENDING_REFRESH_MEDIA = False
_MIRROR_PENDING_TRIGGER_NFO = False
_MIRROR_PENDING_ACCOUNT_ID: int | None = None
_MIRROR_PENDING_MAX_FILES: int = DEFAULT_MAX_FILES_PER_RUN
_MIRROR_LAST_RESULT: dict[str, Any] | None = None
_MIRROR_PROGRESS: dict[str, Any] = {}
_MIRROR_SHUTDOWN_EVENT = threading.Event()


@dataclass(slots=True)
class _SidecarCandidate:
    account_id: int
    account_name: str
    drive_type: str
    drive_key: str
    url_path: str
    fid: str
    pick_code: str
    safe_rel: str
    parent_rel: str
    target_path: Path
    remote_size: int


def shutdown_sidecar_mirror_executor(*, wait: bool = False) -> None:
    """服务退出时通知伴随镜像任务协作停止（兼容钩子）。"""
    _ = wait
    _MIRROR_SHUTDOWN_EVENT.set()


def _escape_like(text: str) -> str:
    return str(text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def is_allowed_sidecar_filename(
    filename: str,
    *,
    dir_strm_stems: frozenset[str] | set[str] | None = None,
) -> bool:
    """判断文件名是否为受支持的伴随元数据（字幕 / NFO / 标准影视海报 / 同目录 .strm 同主干名封面）。"""
    name = str(filename or "").strip()
    if not name or name.startswith("."):
        return False
    lower = name.lower()
    stem, ext = posixpath.splitext(lower)
    if ext in SUBTITLE_EXTS or ext in NFO_EXTS:
        return True
    if ext in ARTWORK_EXTS:
        if stem in _STANDARD_ARTWORK_STEMS:
            return True
        if _STANDARD_ARTWORK_SUFFIX_RE.search(stem):
            return True
        if dir_strm_stems and stem in dir_strm_stems:
            return True
    return False


def _has_sidecar_candidate_ext(filename: str) -> bool:
    name = str(filename or "").strip()
    if not name or name.startswith("."):
        return False
    _stem, ext = posixpath.splitext(name.lower())
    return ext in ALL_SIDECAR_EXTS


def _get_dir_strm_stems(dir_path: Path, cache: dict[Path, frozenset[str]]) -> frozenset[str]:
    cached = cache.get(dir_path)
    if cached is not None:
        return cached
    stems: set[str] = set()
    try:
        for entry in dir_path.iterdir():
            if entry.is_file() and entry.suffix.lower() == ".strm":
                stems.add(entry.stem.lower())
    except OSError as exc:
        logger.debug("列举本地 STRM 主干名失败 dir=%s err=%s", dir_path, exc)
    result = frozenset(stems)
    cache[dir_path] = result
    return result


def _is_excluded_sidecar_path(raw_path: str) -> bool:
    norm = "/" + str(raw_path or "").replace("\\", "/").strip("/")
    return norm == "/_回收" or norm.startswith("/_回收/")


def _iter_cached_sidecar_entries(
    db: Session,
    account_id: int,
    scan_base_path: str,
    *,
    max_bytes: int = DEFAULT_MAX_SIDECAR_BYTES,
):
    from app.services.dl302_strm import _normalize_posix_dir

    base = _normalize_posix_dir(scan_base_path)
    last_id = 0
    while True:
        stmt = select(
            DriveAccountLsdirCache.id,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.name,
            DriveAccountLsdirCache.fid,
            DriveAccountLsdirCache.pick_code,
            DriveAccountLsdirCache.size,
        ).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
            DriveAccountLsdirCache.id > last_id,
        )
        if base != "/":
            esc = _escape_like(base)
            stmt = stmt.where(
                (DriveAccountLsdirCache.full_path == base)
                | (DriveAccountLsdirCache.full_path.like(f"{esc}/%", escape="\\"))
            )
        stmt = stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(_BATCH_SIZE)
        rows = db.execute(stmt).all()
        if not rows:
            break
        for row_id, full_path, name, fid, pick_code, size in rows:
            last_id = int(row_id or 0)
            fp = str(full_path or "").strip()
            fname = str(name or posixpath.basename(fp)).strip()
            if not fp or not _has_sidecar_candidate_ext(fname) or _is_excluded_sidecar_path(fp):
                continue
            sz = int(size or 0)
            if sz > max_bytes:
                continue
            yield (
                fp,
                fname,
                str(fid or "").strip(),
                str(pick_code or "").strip(),
                sz,
            )
        if len(rows) < _BATCH_SIZE:
            break


def _compute_local_sidecar_rel_path(
    *,
    mode: str,
    layout: str,
    account_dir: str,
    output_subdir: str,
    output_relative_path: str,
) -> str:
    from app.services.dl302_strm import _join_relative_output, _safe_strm_path_parts

    rel_norm = str(output_relative_path or "").strip().lstrip("/")
    if not rel_norm:
        return ""
    scoped_rel = _join_relative_output(output_subdir, rel_norm) if output_subdir else rel_norm
    if mode == "independent" and layout != "flat":
        combined = _join_relative_output(account_dir, scoped_rel)
    else:
        combined = scoped_rel
    clean_parts = [p for p in PurePosixPath(combined.replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
    if not clean_parts:
        return ""
    safe_parts = _safe_strm_path_parts(clean_parts)
    return str(PurePosixPath(*safe_parts))


def _stream_download_with_safe_redirects(
    initial_url: str,
    *,
    headers: dict[str, str],
    tmp_path: Path,
    max_bytes: int,
) -> int:
    """v2.50.0 (B-07): 禁用 allow_redirects，逐跳重做 SSRF 校验，跨源自动剥离 Cookie/Authorization/Referer 并接入出站代理。"""
    from app.core.outbound import build_proxies

    cur_url = str(initial_url or "").strip()
    cur_headers = dict(headers)
    for hop in range(_MAX_REDIRECT_HOPS + 1):
        validate_outbound_url(cur_url, allow_private_networks=False, allow_loopback=False)
        proxies = build_proxies("drive_api", target_url=cur_url)
        with requests.get(
            cur_url,
            headers=cur_headers,
            stream=True,
            timeout=(10, 30),
            allow_redirects=False,
            proxies=proxies,
        ) as resp:
            status = int(getattr(resp, "status_code", 0) or 0)
            if status in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or resp.headers.get("location") or "").strip()
                if not loc:
                    raise RuntimeError(f"上游重定向响应（HTTP {status}）缺少 Location")
                if hop >= _MAX_REDIRECT_HOPS:
                    raise RuntimeError(f"伴随文件下载重定向超过 {_MAX_REDIRECT_HOPS} 跳上限")
                next_url = urljoin(cur_url, loc)
                validate_outbound_url(next_url, allow_private_networks=False, allow_loopback=False)
                if not is_same_origin(cur_url, next_url):
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if str(k).strip().lower() not in _SENSITIVE_CROSS_ORIGIN_HEADERS
                    }
                cur_url = next_url
                continue

            if status >= 400:
                raise RuntimeError(f"上游返回 HTTP {status}")
            cl = resp.headers.get("Content-Length")
            if cl and str(cl).isdigit() and int(cl) > max_bytes:
                raise RuntimeError(f"文件体积超上限（{int(cl)} > {max_bytes}）")
            written = 0
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=32768):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise RuntimeError(f"流式下载超过体积上限（>{max_bytes} bytes）")
                    fh.write(chunk)
            return written
    raise RuntimeError("伴随文件下载超过最大重定向次数")


def _default_download_sidecar(
    db: Session | None,
    *,
    drive_key: str,
    url_path: str,
    fid: str,
    pick_code: str,
    target_path: Path,
    max_bytes: int,
    account_id: int | None = None,
) -> int:
    """通过 `/dl2/` 统一引擎解析直链（强制后台低优先级 + 精准锁账号）并安全流式下载后原子落盘。"""
    from app.db.session import SessionLocal
    from app.extensions.runtime.drive_op import PRIORITY_BACKGROUND, drive_op_priority
    from app.services.dl2_redirect import resolve_for_redirect

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

    def _resolve(sess: Session):
        with drive_op_priority(PRIORITY_BACKGROUND):
            return resolve_for_redirect(
                sess,
                drive_key,
                url_path.lstrip("/"),
                user_agent=ua,
                is_head=False,
                already_decoded=True,
                hint_fid=fid or None,
                hint_pick_code=pick_code or "",
                hint_account_id=account_id,
                hint_trusted=bool(fid),
                strict_account_id=account_id,
                priority_override=PRIORITY_BACKGROUND,
            )

    # B-08: 若未显式传入外部会话，则仅在解析直链瞬间使用极短会话并立刻释放，下载过程零 DB 占用
    if db is not None:
        link, _cache_state, _r_ms, _h_ms = _resolve(db)
    else:
        with SessionLocal() as short_db:
            link, _cache_state, _r_ms, _h_ms = _resolve(short_db)

    url = str(getattr(link, "url", "") or "").strip()
    if not url:
        raise RuntimeError("未解析到有效伴随文件直链")

    req_headers: dict[str, str] = {"User-Agent": ua}
    for k, v in getattr(link, "upstream_headers", ()) or ():
        if str(k).strip() and str(v).strip():
            req_headers[str(k)] = str(v)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.part"
    )
    try:
        written = _stream_download_with_safe_redirects(
            url,
            headers=req_headers,
            tmp_path=tmp_path,
            max_bytes=max_bytes,
        )
        os.replace(tmp_path, target_path)
        return written
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError as rm_exc:
            logger.debug("清理伴随文件临时文件失败 path=%s err=%s", tmp_path, rm_exc)
        raise


def _collect_sidecar_candidates(
    db: Session,
    *,
    account_id: int | None,
    only_rel_dirs: set[str] | None,
    max_files: int,
    max_bytes: int,
    require_existing_dir: bool,
) -> dict[str, Any]:
    """阶段 1（短会话）：仅查询本地 lsdir_cache 与本地磁盘元数据，收集待下载候选列表，零网络 I/O。"""
    from app.services.dl302_strm import (
        _is_internal_legacy_casx_path,
        _normalize_relative_media_path,
        _normalize_strm_output_relative_path,
        _sanitize_path_segment,
        _to_relative_media_path,
        extract_account_media_base_paths,
        is_staging_path,
        list_strm_source_accounts,
    )

    config = load_dl302_config(get_or_create_dl302_setting(db))
    root_dir = str(config.get("strm_root_dir") or "/strm")
    mode = str(config.get("strm_mode") or "auto").strip().lower()
    layout = str(config.get("strm_layout") or "account").strip().lower()
    validate_strm_root_path(root_dir)
    root = Path(root_dir).resolve()

    accounts = list_strm_source_accounts(db)
    if account_id is not None:
        if int(account_id) <= 0:
            return {
                "error": f"无效的账号 ID：{account_id}",
                "root_dir": root_dir,
                "candidates": [],
                "candidates_found": 0,
                "skipped_existing": 0,
                "skipped_no_strm_dir": 0,
                "budget_reached": False,
            }
        accounts = [a for a in accounts if int(a.id) == int(account_id)]
        if not accounts:
            return {
                "error": f"未找到已启用且支持 STRM 的网盘账号（id={account_id}）",
                "root_dir": root_dir,
                "candidates": [],
                "candidates_found": 0,
                "skipped_existing": 0,
                "skipped_no_strm_dir": 0,
                "budget_reached": False,
            }

    normalized_filter_dirs: set[str] | None = None
    if only_rel_dirs is not None:
        normalized_filter_dirs = set()
        for d in only_rel_dirs:
            cleaned = str(d or "").replace("\\", "/").strip("/")
            if cleaned == ".":
                cleaned = ""
            if cleaned or str(d or "").strip() in {".", "/"}:
                normalized_filter_dirs.add(cleaned)
        if not normalized_filter_dirs:
            normalized_filter_dirs = None

    candidates_found = 0
    skipped_existing = 0
    skipped_no_strm_dir = 0
    budget_reached = False
    to_download: list[_SidecarCandidate] = []
    seen_local_targets: set[str] = set()
    dir_strm_stems_cache: dict[Path, frozenset[str]] = {}

    for account in accounts:
        if budget_reached:
            break
        drive_type = str(account.drive_type or "").strip()
        drive_key = DL2_DRIVE_TYPE_TO_KEY.get(drive_type)
        if not drive_key:
            continue
        scan_bases = extract_account_media_base_paths(account)
        if not scan_bases:
            continue
        output_subdir = extract_dl302_strm_output_subdir(account)
        acc_name = str(account.name or "").strip() or f"account-{account.id}"
        account_dir = _sanitize_path_segment(acc_name)
        use_full_path_for_url = len(scan_bases) > 1

        for scan_base in scan_bases:
            if budget_reached:
                break
            if is_staging_path(scan_base) or _is_excluded_sidecar_path(scan_base):
                continue
            for raw_full_path, fname, fid, pick_code, remote_size in _iter_cached_sidecar_entries(
                db,
                int(account.id),
                scan_base,
                max_bytes=max_bytes,
            ):
                if _is_internal_legacy_casx_path(raw_full_path) or is_staging_path(raw_full_path):
                    continue
                full_path = _normalize_relative_media_path(raw_full_path)
                rel_path = _to_relative_media_path(full_path, scan_base)
                out_rel = _normalize_strm_output_relative_path(rel_path)
                if not rel_path or not out_rel:
                    continue
                safe_rel = _compute_local_sidecar_rel_path(
                    mode=mode,
                    layout=layout,
                    account_dir=account_dir,
                    output_subdir=output_subdir,
                    output_relative_path=out_rel,
                )
                if not safe_rel or safe_rel in seen_local_targets:
                    continue
                parent_rel = posixpath.dirname(safe_rel).strip("/")
                if normalized_filter_dirs is not None and parent_rel not in normalized_filter_dirs:
                    continue

                target = (root / Path(*PurePosixPath(safe_rel).parts)).resolve()
                if not is_path_within(target, root, strict_child=True):
                    continue

                if require_existing_dir and not target.parent.is_dir():
                    if is_allowed_sidecar_filename(fname):
                        skipped_no_strm_dir += 1
                    continue

                dir_stems = _get_dir_strm_stems(target.parent, dir_strm_stems_cache) if target.parent.is_dir() else frozenset()
                if not is_allowed_sidecar_filename(fname, dir_strm_stems=dir_stems):
                    continue

                seen_local_targets.add(safe_rel)
                candidates_found += 1

                # 去重：磁盘已有同名同大小（含 0 字节远端文件本地已存在时去重）直接跳过
                if target.is_file():
                    try:
                        local_size = int(target.stat().st_size)
                    except OSError:
                        local_size = -1
                    if (remote_size > 0 and local_size == remote_size) or (remote_size <= 0 and local_size >= 0):
                        skipped_existing += 1
                        continue

                if len(to_download) >= max_files:
                    budget_reached = True
                    break

                url_path = full_path if use_full_path_for_url else rel_path
                to_download.append(
                    _SidecarCandidate(
                        account_id=int(account.id),
                        account_name=acc_name,
                        drive_type=drive_type,
                        drive_key=drive_key,
                        url_path=url_path,
                        fid=fid,
                        pick_code=pick_code,
                        safe_rel=safe_rel,
                        parent_rel=parent_rel,
                        target_path=target,
                        remote_size=remote_size,
                    )
                )

    return {
        "error": "",
        "root_dir": root_dir,
        "candidates": to_download,
        "candidates_found": candidates_found,
        "skipped_existing": skipped_existing,
        "skipped_no_strm_dir": skipped_no_strm_dir,
        "budget_reached": budget_reached,
    }


def _execute_sidecar_downloads(
    candidates: list[_SidecarCandidate],
    *,
    db_for_downloader: Session | None,
    dry_run: bool,
    max_bytes: int,
    pace_seconds: float,
    downloader: Callable[..., int] | None,
    progress_cb: Callable[[int, int, int, int], None] | None = None,
) -> dict[str, Any]:
    """阶段 2（无长会话网络下载）：检查账号风控冷却、限速拉取并遇限流/风控单账号早停。"""
    from app.extensions.runtime.drive_op import DriveErrorKind, account_health_gatekeeper, classify_drive_error

    dl_fn = downloader or _default_download_sidecar
    use_custom_dl = downloader is not None
    mirrored_files = 0
    failed_files = 0
    skipped_cooldown = 0
    total_bytes = 0
    mirrored_dirs: set[str] = set()
    samples: list[dict[str, Any]] = []
    errors: list[str] = []
    aborted_accounts: set[int] = set()
    total_planned = len(candidates)

    for idx, cand in enumerate(candidates):
        if _MIRROR_SHUTDOWN_EVENT.is_set() and not dry_run:
            break
        if dry_run:
            mirrored_files += 1
            total_bytes += max(0, cand.remote_size)
            mirrored_dirs.add(cand.parent_rel or ".")
            if len(samples) < 20:
                samples.append({"rel_path": cand.safe_rel, "drive": cand.drive_key, "size": cand.remote_size, "action": "would_mirror"})
            continue

        if cand.account_id in aborted_accounts:
            skipped_cooldown += 1
            continue
        health_key = f"{cand.drive_type}:{cand.account_name}"
        rem_cd = account_health_gatekeeper.get_cooldown_remaining(health_key)
        if rem_cd > 0:
            aborted_accounts.add(cand.account_id)
            skipped_cooldown += 1
            if len(errors) < 10:
                errors.append(f"{cand.account_name}: 账号风控冷却中（剩余 {int(rem_cd)}s），已自动跳过本批")
            continue

        if mirrored_files > 0 and pace_seconds > 0:
            if _MIRROR_SHUTDOWN_EVENT.wait(pace_seconds):
                break
        try:
            if use_custom_dl:
                nbytes = dl_fn(
                    db_for_downloader,
                    drive_key=cand.drive_key,
                    url_path=cand.url_path,
                    fid=cand.fid,
                    pick_code=cand.pick_code,
                    target_path=cand.target_path,
                    max_bytes=max_bytes,
                )
            else:
                nbytes = _default_download_sidecar(
                    db_for_downloader,
                    drive_key=cand.drive_key,
                    url_path=cand.url_path,
                    fid=cand.fid,
                    pick_code=cand.pick_code,
                    target_path=cand.target_path,
                    max_bytes=max_bytes,
                    account_id=cand.account_id,
                )
            mirrored_files += 1
            total_bytes += int(nbytes or 0)
            mirrored_dirs.add(cand.parent_rel or ".")
            if len(samples) < 20:
                samples.append({"rel_path": cand.safe_rel, "drive": cand.drive_key, "size": int(nbytes or 0), "action": "mirrored"})
        except Exception as exc:
            failed_files += 1
            if len(errors) < 10:
                errors.append(f"{cand.safe_rel}: {exc}")
            logger.warning("STRM 伴随元数据镜像失败 path=%s drive=%s err=%s", cand.safe_rel[:160], cand.drive_key, exc)
            classified = classify_drive_error(exc, drive_type=cand.drive_type)
            if classified.kind in (DriveErrorKind.RATE_LIMIT, DriveErrorKind.RISK_CONTROL, DriveErrorKind.AUTH):
                aborted_accounts.add(cand.account_id)
                if classified.kind == DriveErrorKind.RISK_CONTROL:
                    account_health_gatekeeper.record_risk_control(health_key, cooldown_sec=classified.retry_after or 180.0, reason=str(exc)[:120])
                elif classified.kind == DriveErrorKind.RATE_LIMIT:
                    account_health_gatekeeper.record_rate_limit(health_key, cooldown_sec=classified.retry_after or 30.0, reason=str(exc)[:120])
        if progress_cb is not None:
            progress_cb(idx + 1, total_planned, mirrored_files, failed_files)

    return {
        "mirrored_files": mirrored_files,
        "failed_files": failed_files,
        "skipped_cooldown": skipped_cooldown,
        "total_bytes": total_bytes,
        "mirrored_dirs": sorted(mirrored_dirs),
        "samples": samples,
        "errors": errors,
    }


def _build_mirror_result(
    *,
    dry_run: bool,
    trigger: str,
    started_mono: float,
    eff_max_files: int,
    collected: dict[str, Any],
    exec_res: dict[str, Any],
) -> dict[str, Any]:
    duration_ms = int((time.monotonic() - started_mono) * 1000)
    mirrored_files = int(exec_res.get("mirrored_files") or 0)
    failed_files = int(exec_res.get("failed_files") or 0)
    skipped_existing = int(collected.get("skipped_existing") or 0)
    skipped_no_strm_dir = int(collected.get("skipped_no_strm_dir") or 0)
    skipped_cooldown = int(exec_res.get("skipped_cooldown") or 0)
    budget_reached = bool(collected.get("budget_reached"))
    verb = "预演发现" if dry_run else "已镜像"
    msg = (
        f"伴随元数据镜像完成（{trigger}）：{verb} {mirrored_files} 个"
        f"（跳过已存在 {skipped_existing}、无 STRM 目录 {skipped_no_strm_dir}"
    )
    if skipped_cooldown:
        msg += f"、风控冷却跳过 {skipped_cooldown}"
    msg += f"、失败 {failed_files}）"
    if budget_reached:
        msg += f"，已达单批上限 {eff_max_files} 个（剩余文件可继续下一批补齐）"

    result = {
        "ok": failed_files == 0 and skipped_cooldown == 0,
        "partial_failed": failed_files > 0 and mirrored_files > 0,
        "dry_run": bool(dry_run),
        "trigger": trigger,
        "candidates": int(collected.get("candidates_found") or 0),
        "mirrored_files": mirrored_files,
        "skipped_existing": skipped_existing,
        "skipped_no_strm_dir": skipped_no_strm_dir,
        "skipped_cooldown": skipped_cooldown,
        "failed_files": failed_files,
        "total_bytes": int(exec_res.get("total_bytes") or 0),
        "budget_reached": budget_reached,
        "mirrored_dirs": list(exec_res.get("mirrored_dirs") or []),
        "samples": list(exec_res.get("samples") or []),
        "errors": list(exec_res.get("errors") or []),
        "duration_ms": duration_ms,
        "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "message": msg,
    }
    global _MIRROR_LAST_RESULT
    with _MIRROR_LOCK:
        _MIRROR_LAST_RESULT = dict(result)
    return result


def mirror_strm_sidecars(
    db: Session,
    *,
    account_id: int | None = None,
    only_rel_dirs: set[str] | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    max_bytes: int = DEFAULT_MAX_SIDECAR_BYTES,
    pace_seconds: float | None = None,
    require_existing_dir: bool = True,
    trigger: str = "manual",
    downloader: Callable[..., int] | None = None,
) -> dict[str, Any]:
    """扫描已缓存网盘伴随元数据并按限速去重策略镜像至本地 STRM 目录（兼容直接传入 db 会话的单测/同步调用）。"""
    started = time.monotonic()
    eff_max_files = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))
    eff_max_bytes = max(65536, min(50 * 1024 * 1024, int(max_bytes or DEFAULT_MAX_SIDECAR_BYTES)))
    testing_fast = os.getenv("XXM_TESTING") == "1"
    eff_pace = 0.0 if testing_fast else (DEFAULT_PACE_SECONDS if pace_seconds is None else max(0.0, float(pace_seconds)))

    collected = _collect_sidecar_candidates(
        db,
        account_id=account_id,
        only_rel_dirs=only_rel_dirs,
        max_files=eff_max_files,
        max_bytes=eff_max_bytes,
        require_existing_dir=require_existing_dir,
    )
    if collected.get("error"):
        err_res = {
            "ok": False,
            "partial_failed": False,
            "dry_run": bool(dry_run),
            "trigger": trigger,
            "candidates": 0,
            "mirrored_files": 0,
            "skipped_existing": 0,
            "skipped_no_strm_dir": 0,
            "skipped_cooldown": 0,
            "failed_files": 0,
            "total_bytes": 0,
            "budget_reached": False,
            "mirrored_dirs": [],
            "samples": [],
            "errors": [str(collected["error"])],
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": str(collected["error"]),
        }
        return err_res

    exec_res = _execute_sidecar_downloads(
        collected["candidates"],
        db_for_downloader=db,
        dry_run=dry_run,
        max_bytes=eff_max_bytes,
        pace_seconds=eff_pace,
        downloader=downloader,
    )
    return _build_mirror_result(
        dry_run=dry_run,
        trigger=trigger,
        started_mono=started,
        eff_max_files=eff_max_files,
        collected=collected,
        exec_res=exec_res,
    )


def _run_mirror_short_sessions(
    *,
    account_id: int | None = None,
    only_rel_dirs: set[str] | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    max_bytes: int = DEFAULT_MAX_SIDECAR_BYTES,
    pace_seconds: float | None = None,
    trigger: str = "manual",
) -> tuple[dict[str, Any], str]:
    """v2.50.0 (B-08): 生产级三段式短会话执行（选候选即关库 → 无长事务下载 → 返回结果与 root_dir）。"""
    from app.db.session import SessionLocal

    started = time.monotonic()
    eff_max_files = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))
    eff_max_bytes = max(65536, min(50 * 1024 * 1024, int(max_bytes or DEFAULT_MAX_SIDECAR_BYTES)))
    testing_fast = os.getenv("XXM_TESTING") == "1"
    eff_pace = 0.0 if testing_fast else (DEFAULT_PACE_SECONDS if pace_seconds is None else max(0.0, float(pace_seconds)))

    # 阶段 1：极短会话收集候选并立即归还连接池
    with SessionLocal() as read_db:
        collected = _collect_sidecar_candidates(
            read_db,
            account_id=account_id,
            only_rel_dirs=only_rel_dirs,
            max_files=eff_max_files,
            max_bytes=eff_max_bytes,
            require_existing_dir=True,
        )
    root_dir = str(collected.get("root_dir") or "/strm")
    if collected.get("error"):
        err_res = {
            "ok": False,
            "partial_failed": False,
            "dry_run": bool(dry_run),
            "trigger": trigger,
            "candidates": 0,
            "mirrored_files": 0,
            "skipped_existing": 0,
            "skipped_no_strm_dir": 0,
            "skipped_cooldown": 0,
            "failed_files": 0,
            "total_bytes": 0,
            "budget_reached": False,
            "mirrored_dirs": [],
            "samples": [],
            "errors": [str(collected["error"])],
            "duration_ms": int((time.monotonic() - started) * 1000),
            "message": str(collected["error"]),
        }
        return err_res, root_dir

    def _on_progress(done: int, total: int, ok_cnt: int, fail_cnt: int) -> None:
        with _MIRROR_LOCK:
            _MIRROR_PROGRESS.update(
                {
                    "processed": done,
                    "planned": total,
                    "mirrored_files": ok_cnt,
                    "failed_files": fail_cnt,
                }
            )

    with _MIRROR_LOCK:
        _MIRROR_PROGRESS.clear()
        _MIRROR_PROGRESS.update(
            {
                "trigger": trigger,
                "account_id": account_id,
                "planned": len(collected["candidates"]),
                "processed": 0,
                "mirrored_files": 0,
                "failed_files": 0,
                "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
        )

    # 阶段 2：无长 DB 会话执行限速流式下载
    exec_res = _execute_sidecar_downloads(
        collected["candidates"],
        db_for_downloader=None,
        dry_run=dry_run,
        max_bytes=eff_max_bytes,
        pace_seconds=eff_pace,
        downloader=None,
        progress_cb=_on_progress,
    )
    res = _build_mirror_result(
        dry_run=dry_run,
        trigger=trigger,
        started_mono=started,
        eff_max_files=eff_max_files,
        collected=collected,
        exec_res=exec_res,
    )
    return res, root_dir


def get_last_sidecar_mirror_result() -> dict[str, Any] | None:
    with _MIRROR_LOCK:
        return dict(_MIRROR_LAST_RESULT) if isinstance(_MIRROR_LAST_RESULT, dict) else None


def get_sidecar_mirror_status() -> dict[str, Any]:
    """供 `GET /api/dl302/strm/mirror-sidecars/status` 与 `/api/diagnostics/status` 输出实时状态。"""
    with _MIRROR_LOCK:
        return {
            "running": bool(_MIRROR_RUNNING),
            "pending": bool(_MIRROR_PENDING),
            "progress": dict(_MIRROR_PROGRESS) if _MIRROR_RUNNING else None,
            "last_result": dict(_MIRROR_LAST_RESULT) if isinstance(_MIRROR_LAST_RESULT, dict) else None,
        }


def run_sidecar_mirror_once(
    *,
    root_dir: str | None = None,
    dirty_dirs: set[str] | list[str] | None = None,
    account_id: int | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    trigger: str = "post_ingest",
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    db: Session | None = None,
) -> dict[str, Any]:
    """显式同步单次伴随元数据镜像入口（供 PostIngestPipeline Stage 2 及兼容调用使用）。"""
    global _MIRROR_RUNNING, _MIRROR_LAST_RESULT
    from app.db.session import SessionLocal
    from app.services import audit

    _ = root_dir
    if _MIRROR_SHUTDOWN_EVENT.is_set() and not dry_run:
        return {
            "ok": False,
            "skipped": True,
            "reason": "shutting_down",
            "mirrored_files": 0,
            "mirrored_dirs": [],
            "errors": ["shutting_down"],
        }

    norm_dirs = {str(d).replace("\\", "/").strip("/") for d in (dirty_dirs or ()) if str(d or "").strip()}
    if dirty_dirs is not None and not norm_dirs:
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_dirty_dirs",
            "mirrored_files": 0,
            "mirrored_dirs": [],
            "errors": [],
        }

    only_dirs: set[str] | None = norm_dirs if dirty_dirs is not None else None
    eff_max = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))

    with _MIRROR_LOCK:
        _MIRROR_RUNNING = True
    try:
        if db is not None:
            res = mirror_strm_sidecars(
                db,
                account_id=account_id,
                only_rel_dirs=only_dirs,
                dry_run=bool(dry_run),
                max_files=eff_max,
                pace_seconds=0.0 if os.getenv("XXM_TESTING") == "1" else None,
                trigger=trigger,
            )
            eff_root = str(root_dir or "/strm")
        else:
            res, eff_root = _run_mirror_short_sessions(
                account_id=account_id,
                only_rel_dirs=only_dirs,
                dry_run=bool(dry_run),
                max_files=eff_max,
                trigger=trigger,
            )
        with _MIRROR_LOCK:
            _MIRROR_LAST_RESULT = dict(res)
        if actor_user_id is not None:
            try:
                with SessionLocal() as audit_db:
                    audit.write_audit_log(
                        audit_db,
                        actor_user_id=int(actor_user_id),
                        action="dl302.strm.mirror_sidecars",
                        target_type="dl302_setting",
                        target_id=str(account_id) if account_id else "all",
                        ip=ip,
                        user_agent=user_agent,
                        success=bool(res.get("ok")),
                        detail=str(res.get("message") or "")[:200],
                    )
                    audit_db.commit()
            except Exception as audit_exc:
                logger.debug("write sidecar mirror audit log failed: %s", audit_exc)
        out = dict(res)
        out.setdefault("root_dir", eff_root)
        return out
    finally:
        with _MIRROR_LOCK:
            _MIRROR_RUNNING = False


def schedule_async_sidecar_mirror(
    *,
    trigger: str = "strm_sync",
    account_id: int | None = None,
    only_rel_dirs: set[str] | None = None,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    refresh_media_after: bool = False,
    refresh_dirs: set[str] | None = None,
    trigger_nfo_after: bool = False,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> bool:
    """单飞独立后台执行器异步镜像伴随元数据，合并挂起目录范围，支持镜像→NFO→单次刷库串联。"""
    global _MIRROR_RUNNING, _MIRROR_PENDING, _MIRROR_PENDING_DIRS
    global _MIRROR_PENDING_REFRESH_DIRS, _MIRROR_PENDING_REFRESH_MEDIA, _MIRROR_PENDING_TRIGGER_NFO
    global _MIRROR_PENDING_ACCOUNT_ID, _MIRROR_PENDING_MAX_FILES

    if _MIRROR_SHUTDOWN_EVENT.is_set():
        return False

    norm_dirs = set(only_rel_dirs) if only_rel_dirs is not None else None
    norm_refresh_dirs = set(refresh_dirs or only_rel_dirs or ())

    with _MIRROR_LOCK:
        if _MIRROR_RUNNING:
            _MIRROR_PENDING = True
            if norm_dirs is None or _MIRROR_PENDING_DIRS is None:
                _MIRROR_PENDING_DIRS = None
            else:
                _MIRROR_PENDING_DIRS.update(norm_dirs)
            if refresh_media_after:
                _MIRROR_PENDING_REFRESH_MEDIA = True
                _MIRROR_PENDING_REFRESH_DIRS.update(norm_refresh_dirs)
            if trigger_nfo_after:
                _MIRROR_PENDING_TRIGGER_NFO = True
            if account_id is None:
                _MIRROR_PENDING_ACCOUNT_ID = None
            elif _MIRROR_PENDING_ACCOUNT_ID is None:
                _MIRROR_PENDING_ACCOUNT_ID = account_id
            _MIRROR_PENDING_MAX_FILES = max(_MIRROR_PENDING_MAX_FILES, int(max_files or DEFAULT_MAX_FILES_PER_RUN))
            return False
        _MIRROR_RUNNING = True
        _MIRROR_PENDING = False
        _MIRROR_PENDING_DIRS = set()
        _MIRROR_PENDING_REFRESH_DIRS = set()
        _MIRROR_PENDING_REFRESH_MEDIA = False
        _MIRROR_PENDING_TRIGGER_NFO = False
        _MIRROR_PENDING_ACCOUNT_ID = None
        _MIRROR_PENDING_MAX_FILES = DEFAULT_MAX_FILES_PER_RUN

    def _worker() -> None:
        global _MIRROR_RUNNING, _MIRROR_PENDING, _MIRROR_PENDING_DIRS
        global _MIRROR_PENDING_REFRESH_DIRS, _MIRROR_PENDING_REFRESH_MEDIA, _MIRROR_PENDING_TRIGGER_NFO
        global _MIRROR_PENDING_ACCOUNT_ID, _MIRROR_PENDING_MAX_FILES
        from app.db.session import SessionLocal
        from app.services import audit
        from app.services.dl302_strm_parts.media_refresh import refresh_media_for_strm_dirty_dirs

        cur_dirs = norm_dirs
        cur_refresh_dirs = set(norm_refresh_dirs)
        cur_refresh_media = bool(refresh_media_after)
        cur_trigger_nfo = bool(trigger_nfo_after)
        cur_account_id = account_id
        cur_max_files = int(max_files or DEFAULT_MAX_FILES_PER_RUN)
        cur_actor = actor_user_id

        while True:
            try:
                res, root_dir = _run_mirror_short_sessions(
                    account_id=cur_account_id,
                    only_rel_dirs=cur_dirs,
                    dry_run=False,
                    max_files=cur_max_files,
                    trigger=trigger,
                )
                with _MIRROR_LOCK:
                    _MIRROR_LAST_RESULT = dict(res)
                logger.info("async sidecar mirror finished: %s", res.get("message"))
                if cur_actor is not None:
                    try:
                        with SessionLocal() as audit_db:
                            audit.write_audit_log(
                                audit_db,
                                actor_user_id=int(cur_actor),
                                action="dl302.strm.mirror_sidecars",
                                target_type="dl302_setting",
                                target_id=str(cur_account_id) if cur_account_id else "all",
                                ip=ip,
                                user_agent=user_agent,
                                success=bool(res.get("ok")),
                                detail=str(res.get("message") or "")[:200],
                            )
                            audit_db.commit()
                    except Exception as audit_exc:
                        logger.debug("write sidecar mirror audit log failed: %s", audit_exc)
                # M-07: 先镜像伴随文件 -> 再按需同步执行 NFO 补全 -> 最后单次通知 Emby/Jellyfin 局部刷新
                if cur_trigger_nfo:
                    try:
                        from app.services.media_post.nfo import run_strm_nfo_backfill_sync

                        run_strm_nfo_backfill_sync(trigger=f"sidecar_mirror:{trigger}")
                    except Exception as nfo_exc:
                        logger.debug("post-mirror nfo backfill skipped: %s", nfo_exc)
                final_refresh_dirs = set(cur_refresh_dirs) | set(res.get("mirrored_dirs") or ())
                if cur_refresh_media and final_refresh_dirs:
                    with SessionLocal() as ref_db:
                        refresh_media_for_strm_dirty_dirs(
                            ref_db,
                            root_dir=root_dir,
                            changed_dirs=sorted(final_refresh_dirs),
                            trigger=f"sidecar_mirror:{trigger}",
                        )
                        ref_db.commit()
            except Exception:
                logger.exception("async sidecar mirror failed trigger=%s", trigger)

            with _MIRROR_LOCK:
                if _MIRROR_PENDING and not _MIRROR_SHUTDOWN_EVENT.is_set():
                    _MIRROR_PENDING = False
                    cur_dirs = None if _MIRROR_PENDING_DIRS is None else set(_MIRROR_PENDING_DIRS)
                    cur_refresh_dirs = set(_MIRROR_PENDING_REFRESH_DIRS)
                    cur_refresh_media = bool(_MIRROR_PENDING_REFRESH_MEDIA)
                    cur_trigger_nfo = bool(_MIRROR_PENDING_TRIGGER_NFO)
                    cur_account_id = _MIRROR_PENDING_ACCOUNT_ID
                    cur_max_files = int(_MIRROR_PENDING_MAX_FILES or DEFAULT_MAX_FILES_PER_RUN)
                    cur_actor = None
                    _MIRROR_PENDING_DIRS = set()
                    _MIRROR_PENDING_REFRESH_DIRS = set()
                    _MIRROR_PENDING_REFRESH_MEDIA = False
                    _MIRROR_PENDING_TRIGGER_NFO = False
                    _MIRROR_PENDING_ACCOUNT_ID = None
                    _MIRROR_PENDING_MAX_FILES = DEFAULT_MAX_FILES_PER_RUN
                    continue
                _MIRROR_RUNNING = False
                return

    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.submit(
            "sidecar_mirror",
            lambda _ctx: _worker(),
            name=f"伴随元数据镜像:{trigger}",
            max_concurrency=1,
            stoppable=False,
        )
    except Exception as exc:
        with _MIRROR_LOCK:
            _MIRROR_RUNNING = False
        logger.warning("submit async sidecar mirror failed: %s", exc)
        return False
    return True


def run_sidecar_mirror_for_api(
    *,
    account_id: int | None = None,
    dry_run: bool = False,
    max_files: int = DEFAULT_MAX_FILES_PER_RUN,
    sync: bool = False,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """供路由层调用的入口（B-08）：
    - `dry_run=True`：短会话快速预演（零下载、零锁库）立即返回完整候选统计；
    - `dry_run=False` 且 `sync=False`（默认）：投递后台单飞执行器毫秒返回（杜绝 50s 超时与双线程撞 `.part`）；
    - `sync=True`：三段式短会话同步执行（供脚本/单测）。
    """
    from app.db.session import SessionLocal
    from app.services import audit

    eff_max = max(1, min(2000, int(max_files or DEFAULT_MAX_FILES_PER_RUN)))
    if not dry_run and not sync:
        # 先做轻量参数校验（如非法/不存在的 account_id 直接 200 返回错误，不误报已排队）
        if account_id is not None:
            with SessionLocal() as check_db:
                from app.services.dl302_strm import list_strm_source_accounts

                valid_ids = {int(a.id) for a in list_strm_source_accounts(check_db)}
                if int(account_id) <= 0 or int(account_id) not in valid_ids:
                    return {
                        "ok": False,
                        "queued": False,
                        "running": False,
                        "dry_run": False,
                        "message": f"未找到已启用且支持 STRM 的网盘账号（id={account_id}）",
                        "errors": [f"invalid account_id={account_id}"],
                    }
        started_new = schedule_async_sidecar_mirror(
            trigger="manual",
            account_id=account_id,
            max_files=eff_max,
            refresh_media_after=False,
            actor_user_id=actor_user_id,
            ip=ip,
            user_agent=user_agent,
        )
        return {
            "ok": True,
            "queued": True,
            "started": bool(started_new),
            "running": True,
            "dry_run": False,
            "max_files": eff_max,
            "account_id": account_id,
            "message": (
                f"已启动后台伴随元数据镜像（单批上限 {eff_max} 个），请通过状态栏实时查看进度"
                if started_new
                else "当前已有伴随元数据镜像在后台执行，本次请求已自动合并排队"
            ),
        }

    res, _root_dir = _run_mirror_short_sessions(
        account_id=account_id,
        dry_run=bool(dry_run),
        max_files=eff_max,
        trigger="manual",
    )
    if actor_user_id is not None:
        with SessionLocal() as audit_db:
            audit.write_audit_log(
                audit_db,
                actor_user_id=int(actor_user_id),
                action="dl302.strm.mirror_sidecars",
                target_type="dl302_setting",
                target_id=str(account_id) if account_id else "all",
                ip=ip,
                user_agent=user_agent,
                success=bool(res.get("ok")),
                detail=str(res.get("message") or "")[:200],
            )
            audit_db.commit()
    return res
