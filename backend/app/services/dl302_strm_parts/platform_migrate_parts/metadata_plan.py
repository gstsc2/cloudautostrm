"""跨平台 STRM 一键改写（保留本地 NFO/海报/字幕）与只读本地元数据导入引擎。

双模式零迁移设计：
1. 模式 1（rewrite_strm）：原地将其他 302/STRM 平台（CloudMediaSync / P115StrmHelper /
   OpenList / CloudDrive2 / Symedia 等）生成的存量 `.strm` 首行改写为本系统标准 302 播放地址：
   - 4 级零网盘 API 匹配（ID/PickCode 直连 → 自动路径前缀对齐 → URL 路径提取 → 唯一父目录+文件名兜底）；
   - 绝对零删除（不删任何 .nfo / 图片 / 字幕 / 未匹配或歧义 .strm）；
   - 改写前自动 ZIP 备份待改 `.strm`，支持一键原子回滚（防 ZIP Slip）。
2. 模式 2（import_metadata）：从旧平台目录（支持只读挂载如 `/media/115`）一键导入现成本地元数据
   （.nfo / 海报剧照 / 外挂字幕 / -mediainfo.json）到目标 STRM 目录：
   - 源目录严格只读零改动，绝不复制旧 `.strm` 或视频文件；
   - 自动探测源→目标目录层级偏移，默认仅迁移目标已有对应 `.strm` 的作品目录；
   - 同卷优先硬链接（0 额外空间），跨卷差量原子复制，默认跳过已存在文件，支持实时进度与安全暂停。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Iterator
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import zipfile

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import get_allowed_local_roots, is_path_within, validate_strm_root_path
from app.core.settings import settings
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.background_jobs import JobContext, background_job_manager

logger = logging.getLogger(__name__)

from app.services.dl302_strm_parts.platform_migrate_parts.matching import (_BACKUP_META_MEMBER, _BACKUP_NAME_RE, _CacheMatchIndex, _MAX_PREVIEW_SAMPLES, _MAX_UNMATCHED_PREFIXES, _MAX_UNMATCHED_SAMPLES, _METADATA_IMAGE_EXTS, _METADATA_SUBTITLE_EXTS, _PreviewCancelledError, _SAMPLE_ALIGN_LIMIT, _facade, _join_root_rel, _norm_dir_key, _now_utc_z, _resolve_rel_to_strm_root, _validate_safe_mapped_rel)
from app.services.dl302_strm_parts.platform_migrate_parts.scanning import (_SEASON_SUBDIR_RE, _TargetStrmSnapshot, _detect_best_strm_alignment, _extract_unmatched_prefix_bucket, _is_allowed_metadata_target_dir, _iter_disk_strm_files, _map_rel_path, _match_single_strm, _resolve_canonical_target_rel, _scan_target_strm_tree, posixpath_dirname)

MAX_STRM_ZIP_ENTRIES = 10_000
MAX_STRM_ZIP_BYTES = 64 << 20
MAX_STRM_MEMBER_BYTES = 1 << 20


def _strm_limits() -> dict[str, int]:
    return dict(max_entries=MAX_STRM_ZIP_ENTRIES, max_bytes=MAX_STRM_ZIP_BYTES,
                max_member_bytes=MAX_STRM_MEMBER_BYTES)


def open_strm_backup(path: Path):
    from app.core.archive_safety import bounded_zip

    return bounded_zip(path, **_strm_limits())


def _prepare_strm_backup(target: Path, files: list[tuple[Path, str]], *,
                         includes_orphans: bool, create_backup: bool) -> str | None:
    """Validate the entire plan before any rewrite or move. Never append after publication."""
    from app.core.archive_safety import check_zip_budget, validate_member_path

    meta = json.dumps(dict(created_at=_now_utc_z(), target_dir=target.as_posix(), file_count=len(files),
                           includes_pruned_orphans=includes_orphans), ensure_ascii=False).encode("utf-8")
    if len(files) + 1 > MAX_STRM_ZIP_ENTRIES:
        raise ValueError("安全限制：归档成员数过多，请分批迁移")
    sizes = [len(meta)]
    for fp, rel in files:
        validate_member_path(rel)
        if fp.is_symlink() or not rel.lower().endswith(".strm"):
            raise ValueError("STRM 备份文件无效")
        sizes.append(fp.stat().st_size)
    check_zip_budget(sizes, **_strm_limits())
    if not create_backup:
        return None

    backup_dir = Path(settings.resolved_app_data_dir).resolve() / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    name = f"strm-platform-migrate-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}.zip"
    path = backup_dir / name
    # Keep incomplete archives out of the rollback list. Reopen with the
    # rollback reader to check the actual directory, names and sizes.
    with tempfile.NamedTemporaryFile(dir=backup_dir, delete=False) as tmp:  # media-fs-perm: allowed-private-data
        stage = Path(tmp.name)
    try:
        with zipfile.ZipFile(stage, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(_BACKUP_META_MEMBER, meta)
            for (fp, rel), size in zip(files, sizes[1:]):
                with fp.open("rb") as src:
                    data = src.read(size + 1)
                if len(data) != size:
                    raise ValueError("备份期间 STRM 文件大小发生变化，请重试")
                zf.writestr(rel, data)
        with open_strm_backup(stage) as archive:
            read_strm_meta(archive)
        os.link(stage, path)
    finally:
        stage.unlink(missing_ok=True)
    return name


def read_strm_member(zf: zipfile.ZipFile, member: str) -> bytes:
    info = zf.getinfo(member)
    with zf.open(info) as stream:
        data = stream.read(min(info.file_size, MAX_STRM_MEMBER_BYTES) + 1)
    if len(data) != info.file_size or len(data) > MAX_STRM_MEMBER_BYTES:
        raise ValueError("STRM 备份成员实际解压体积异常")
    return data


def read_strm_meta(zf: zipfile.ZipFile) -> dict[str, Any]:
    if _BACKUP_META_MEMBER not in zf.namelist():
        return {}
    meta = json.loads(read_strm_member(zf, _BACKUP_META_MEMBER).decode("utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("STRM 备份元数据格式无效")
    return meta


def list_platform_migrate_backups(limit: int = 8) -> list[dict[str, Any]]:
    """列出最近可一键回滚的跨平台 STRM 改写 ZIP 备份。"""
    backup_dir = Path(settings.resolved_app_data_dir).resolve() / "backups"
    if not backup_dir.exists() or not backup_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    files = sorted(
        (p for p in backup_dir.iterdir() if p.is_file() and _BACKUP_NAME_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for fp in files[: max(1, int(limit))]:
        meta: dict[str, Any] = {}
        try:
            with open_strm_backup(fp) as zf:
                meta = read_strm_meta(zf)
        except Exception as exc:
            logger.debug("read migrate backup meta skipped file=%s err=%s", fp.name, exc)
        st = fp.stat()
        items.append(
            {
                "backup_filename": fp.name,
                "size_bytes": int(st.st_size or 0),
                "created_at": str(meta.get("created_at") or datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")),
                "target_dir": str(meta.get("target_dir") or ""),
                "file_count": int(meta.get("file_count") or 0),
            }
        )
    return items

def _is_tmdb_configured_for_backfill(db: Session) -> bool:
    try:
        from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

        cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
        return bool(str(cfg.get("api_key") or "").strip())
    except Exception as exc:
        logger.debug("check tmdb configured skipped: %s", exc)
        return False

def _check_orphan_prune_guard(
    db: Session,
    *,
    account_ids: list[int] | None,
    cache_idx: _CacheMatchIndex | None,
) -> tuple[bool, str]:
    """v2.55.0 / B-09: 目标孤儿 .strm 清理完整性硬守卫（Fail-Closed）——逐账号核验缓存非空、未在扫盘、无未完成断点且禁止子集账号删公共目录。"""
    if cache_idx is None or cache_idx.total_media_items <= 0:
        return False, "所选网盘账号目录缓存为空，已自动关闭孤儿清理以防误删"
    scope_set = {int(x) for x in (account_ids or []) if int(x) > 0}
    try:
        from app.services import dl302_strm as strm
        from app.services.drive_account_lsdir_scan import is_account_scan_running, scan_is_complete

        cfg = strm.load_effective_strm_config(db)
        enabled_accounts = list(
            db.scalars(
                select(DriveAccount).where(DriveAccount.enabled.is_(True), DriveAccount.drive_type.in_(strm._strm_active_drive_types(db))).order_by(DriveAccount.id.asc())
            ).all()
        )
        strm_accounts = [acc for acc in enabled_accounts if strm.account_supports_strm_302(acc)[0]]
        if scope_set:
            all_strm_ids = {int(acc.id) for acc in strm_accounts}
            unselected = all_strm_ids - scope_set
            if unselected:
                return (
                    False,
                    "仅勾选了部分网盘账号，为防在公共 STRM 目录中误删其他账号的有效 .strm，已保护跳过孤儿清理",
                )
        cookie_missing_ids = {
            int(it.get("account_id") or 0)
            for it in strm.list_strm_cookie_missing_accounts(db)
            if it.get("account_id")
        }
        for acc in strm_accounts:
            aid = int(acc.id)
            aname = str(acc.name or f"#{aid}")
            dt = str(acc.drive_type or "")
            rstat = str(getattr(acc, "runtime_status", "") or "").strip().lower()
            if rstat and rstat not in ("active", "ok"):
                return False, f"账号「{aname}」当前状态异常（{rstat}），为防缓存不全误删，已保护跳过孤儿清理"
            if aid in cookie_missing_ids:
                return False, f"账号「{aname}」缺少可用 Cookie，为防误删，已保护跳过孤儿清理"
            if is_account_scan_running(aid):
                return False, f"账号「{aname}」正在扫盘中，请等待扫盘完成后再执行孤儿清理"
            if not scan_is_complete(account_id=aid, drive_type=dt):
                return False, f"账号「{aname}」存在未完成/失败/暂停的扫盘状态或断点，为防误删，已保护跳过孤儿清理"
            sources = strm.list_account_strm_sources(cfg, acc)
            if sources:
                has_file = (
                    db.execute(
                        select(DriveAccountLsdirCache.id)
                        .where(
                            DriveAccountLsdirCache.account_id == aid,
                            DriveAccountLsdirCache.is_dir.is_(False),
                        )
                        .limit(1)
                    ).first()
                    is not None
                )
                if not has_file:
                    return False, f"账号「{aname}」目录缓存为空，为防跨账号误删，已保护跳过孤儿清理"
    except Exception as exc:
        logger.debug("check orphan prune per-account guard skipped: %s", exc)
        return False, "无法确认各网盘账号缓存完整性，已保护跳过孤儿清理"

    try:
        from app.services.dl302_strm_parts.jobs import list_strm_scan_checkpoints

        checkpoints = list_strm_scan_checkpoints(db)
        blocking_cp = [
            str(cp.get("account_name") or cp.get("account_id") or "")
            for cp in (checkpoints or [])
            if not scope_set or int(cp.get("account_id") or 0) in scope_set
        ]
        if blocking_cp:
            return (
                False,
                f"检测到网盘存在未完成的扫盘断点（{', '.join(blocking_cp[:3])}），为防缓存不全误删，已保护跳过孤儿清理",
            )
    except Exception as exc:
        logger.debug("check orphan prune checkpoint guard skipped: %s", exc)
        return False, "无法确认扫盘断点完整性，已保护跳过孤儿清理"
    try:
        from app.services import drive_account_lsdir_refresh_status as refresh_status

        statuses = refresh_status.list_statuses(list(scope_set) if scope_set else None)
        for st in statuses or []:
            if str((st or {}).get("status") or "").lower() in {"queued", "running"}:
                return False, "网盘目录缓存正在刷新中，请等待刷新完成后再执行孤儿清理"
    except Exception as exc:
        logger.debug("check orphan prune active refresh skipped: %s", exc)
        return False, "无法确认网盘缓存刷新状态，已保护跳过孤儿清理"
    return True, ""

def _compute_missing_nfo_from_snapshot(
    snapshot: _TargetStrmSnapshot,
    *,
    planned_import_nfo_dirs_key: set[str] | None = None,
    excluded_strm_rels: set[str] | None = None,
) -> tuple[int, list[str]]:
    """纯内存核算目标快照内仍缺 .nfo 的作品目录（0 额外磁盘遍历，自动识别季父目录 tvshow.nfo 及待导入 NFO）。"""
    from app.services.strm_scrape.batch_engine import is_season_dir_name

    excluded = {str(r).strip("/") for r in (excluded_strm_rels or set())}
    planned_nfo = {_norm_dir_key(d) for d in (planned_import_nfo_dirs_key or set())}
    missing_dirs: list[str] = []

    for dir_key, orig_rel in sorted(snapshot.direct_strm_dirs.items()):
        if excluded:
            dir_strms = snapshot.strm_rels_by_dir.get(dir_key) or []
            if not any(r.strip("/") not in excluded for r in dir_strms):
                continue
        if dir_key in planned_nfo or dir_key in snapshot.dirs_with_nfo:
            continue
        last_seg = orig_rel.rsplit("/", 1)[-1] if orig_rel else ""
        if orig_rel and (_SEASON_SUBDIR_RE.match(last_seg) or is_season_dir_name(last_seg)):
            parent_rel = posixpath_dirname(orig_rel)
            parent_key = _norm_dir_key(parent_rel)
            if parent_key in planned_nfo or parent_key in snapshot.dirs_with_tvshow_nfo:
                continue
        missing_dirs.append(orig_rel or "(根目录)")
    return len(missing_dirs), missing_dirs[:15]

def _collect_missing_nfo_strm_dirs(
    target_root: Path,
    *,
    planned_import_nfo_dirs_lower: set[str] | None = None,
    excluded_strm_rels: set[str] | None = None,
    snapshot: _TargetStrmSnapshot | None = None,
) -> tuple[int, list[str]]:
    """v2.55.0: 统计目标 STRM 目录下仍缺少 .nfo 的作品目录数与样本（复用单趟快照免重复遍历）。"""
    snap = snapshot if snapshot is not None else _scan_target_strm_tree(target_root)
    return _compute_missing_nfo_from_snapshot(
        snap,
        planned_import_nfo_dirs_key=planned_import_nfo_dirs_lower,
        excluded_strm_rels=excluded_strm_rels,
    )

def _estimate_orphan_empty_dirs(
    all_strm_rels: list[str],
    orphan_rels: set[str],
) -> int:
    """估算清理 orphan_rels 后将变为无 .strm 的单版本空作品目录数（多版本目录仍有剩余 .strm 不计入）。"""
    if not orphan_rels:
        return 0
    total_by_dir: Counter[str] = Counter()
    orphan_by_dir: Counter[str] = Counter()
    for rel in all_strm_rels:
        pdir = posixpath_dirname(rel)
        if not pdir:
            continue
        total_by_dir[pdir] += 1
        if rel in orphan_rels:
            orphan_by_dir[pdir] += 1
    return sum(1 for d, ocnt in orphan_by_dir.items() if ocnt > 0 and ocnt >= total_by_dir.get(d, 0))


def _strm_first_line(raw: bytes) -> str:
    return raw.partition(b"\n")[0].partition(b"\r")[0].decode("utf-8", "replace").strip()


@dataclass
class _OrphanPlan:
    alignment: tuple[str, str, str] = ("", "", "rel")
    digests: dict[str, bytes] = field(default_factory=dict)
    nfo_digests: dict[str, bytes] = field(default_factory=dict)

    def record(self, fp: Path, rel: str, digest: bytes) -> None:
        self.digests[rel] = digest
        nfo = fp.with_suffix(".nfo")
        try:
            if not nfo.is_symlink() and nfo.is_file():
                with nfo.open("rb") as fh:
                    self.nfo_digests[rel] = hashlib.file_digest(fh, "sha256").digest()
        except OSError as exc:
            logger.debug("Cannot fingerprint companion NFO %s: %s", nfo, exc)

    def verify_strm(self, fp: Path, rel: str, still_unmatched: Callable[[str, str], bool]) -> bool:
        with fp.open("rb") as fh:
            raw = fh.read(MAX_STRM_MEMBER_BYTES + 1)
        return (len(raw) <= MAX_STRM_MEMBER_BYTES and hashlib.sha256(raw).digest() == self.digests.get(rel)
                and still_unmatched(rel, _strm_first_line(raw)))


def _find_orphan_strm_targets(
    target_path: Path,
    *,
    cache_idx: _CacheMatchIndex,
    explicit_strip: str | None = None,
    explicit_prepend: str | None = None,
    plan: _OrphanPlan | None = None,
) -> tuple[list[tuple[Path, str]], int, list[str]]:
    """基于本地目录缓存识别目标目录中网盘已不存在的孤儿 .strm（严格排除歧义项，仅纳入确切 unmatched）。"""
    disk_entries: list[tuple[Path, str, str, bytes]] = []
    for fp, rel in _iter_disk_strm_files(target_path):
        try:
            with fp.open("rb") as fh:
                raw = fh.read(MAX_STRM_MEMBER_BYTES + 1) if plan else fh.readline()
            first_line = _strm_first_line(raw)
        except OSError as exc:
            logger.debug("read strm for orphan check skipped path=%s err=%s", fp, exc)
            continue
        disk_entries.append((fp, rel, first_line, hashlib.sha256(raw).digest() if plan else b""))
    if not disk_entries:
        return [], 0, []

    sample_rels = [rel for _, rel, _, _ in disk_entries[:_SAMPLE_ALIGN_LIMIT]]
    best_strip, best_prepend, align_field = _detect_best_strm_alignment(
        sample_rels,
        cache_idx,
        explicit_strip=explicit_strip,
        explicit_prepend=explicit_prepend,
    )
    if plan:
        plan.alignment = best_strip, best_prepend, align_field
    orphans: list[tuple[Path, str]] = []
    for fp, rel, first_line, digest in disk_entries:
        strategy, ref = _match_single_strm(
            rel,
            first_line,
            cache_idx,
            strip_prefix=best_strip,
            prepend_prefix=best_prepend,
            align_field=align_field,
        )
        if ref is None and strategy == "unmatched":
            if plan:
                plan.record(fp, rel, digest)
            orphans.append((fp, rel))
    orphan_rel_set = {rel for _, rel in orphans}
    empty_dirs_cnt = _estimate_orphan_empty_dirs([rel for _, rel, _, _ in disk_entries], orphan_rel_set)
    return orphans, empty_dirs_cnt, [rel for _, rel in orphans[:15]]

def _prune_orphan_strms_with_backup(
    target_path: Path,
    orphan_files: list[tuple[Path, str]],
    *,
    eff_strm_root: Path,
    eff_mode: str,
    plan: _OrphanPlan,
    still_unmatched: Callable[[str, str], bool],
    existing_backup_filename: str | None = None,
    create_backup: bool = True,
    trigger: str = "platform_migrate",
) -> dict[str, Any]:
    """安全清理确认失联的目标孤儿 .strm、同名 sidecar 及单版本空作品文件夹，删前 ZIP 备份并局部刷新 Emby。"""
    strm = _facade()
    if not orphan_files:
        return {"pruned_orphans": 0, "pruned_sidecars": 0, "removed_dirs": [], "backup_filename": existing_backup_filename}

    backup_filename = existing_backup_filename
    if not backup_filename:
        backup_filename = _prepare_strm_backup(
            target_path, orphan_files, includes_orphans=True, create_backup=create_backup,
        )
    elif create_backup:
        with open_strm_backup(Path(settings.resolved_app_data_dir) / "backups" / backup_filename) as zf:
            names = set(zf.namelist())
            if any(rel not in names for _, rel in orphan_files):
                raise ValueError("孤儿 STRM 未包含在迁移备份中，已停止清理")

    # M-21: 将孤儿 .strm 与同目录伴随 NFO/海报/字幕一并安全移入 .trash/（可恢复，杜绝未进 ZIP 备份的 sidecar 被永久 unlink）
    from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK

    pruned_orphans = 0
    pruned_sidecars = 0
    removed_dirs: set[str] = set()
    removed_rels: list[str] = []
    resolved_target = target_path.resolve()
    trash_ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    trash_base = (resolved_target / ".trash" / f"platform-migrate-{trash_ts}").resolve()

    def _move_to_trash(src_file: Path, rel: str, strm_path: Path) -> bool:
        try:
            if src_file.is_symlink() or not src_file.is_file():
                return False
            src_res = src_file.resolve()
            if not is_path_within(src_res, resolved_target, strict_child=True):
                return False
            rel_item = src_res.relative_to(resolved_target).as_posix()
            dst_item = (trash_base / Path(rel_item)).resolve()
            if not is_path_within(dst_item, trash_base, strict_child=True):
                return False
            from app.core.path_utils import ensure_world_readable_dir

            before = src_file.stat()
            if src_file == strm_path:
                if not plan.verify_strm(src_file, rel, still_unmatched):
                    return False
            elif src_file.suffix.lower() == ".nfo":
                with src_file.open("rb") as fh:
                    if hashlib.file_digest(fh, "sha256").digest() != plan.nfo_digests.get(rel):
                        return False
            ensure_world_readable_dir(dst_item.parent)
            # Do not move a replacement or take a companion from a recreated STRM.
            after = src_file.lstat()
            if (not os.path.samestat(before, after) or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns):
                return False
            if src_file != strm_path and (strm_path.exists() or strm_path.is_symlink()):
                return False
            shutil.move(str(src_res), str(dst_item))
            return True
        except OSError as mv_exc:
            logger.debug("移入回收区失败 path=%s err=%s", src_file, mv_exc)
            return False

    for _fp, rel in orphan_files:
        raw_fp = resolved_target / Path(str(rel or "").strip().lstrip("/"))
        if raw_fp.is_symlink() or not raw_fp.exists():
            continue
        fp_res = raw_fp.resolve()
        if not is_path_within(fp_res, resolved_target, strict_child=True):
            continue
        stem = fp_res.stem
        parent_dir = fp_res.parent
        if not _move_to_trash(fp_res, rel, fp_res):
            continue
        pruned_orphans += 1
        removed_rels.append(rel)
        pdir = posixpath_dirname(rel)
        if pdir:
            removed_dirs.add(pdir)
        # 联动移入同名 sidecar（<stem>.nfo / <stem>-mediainfo.json / 同名海报与多语言字幕）到 .trash/
        if stem and parent_dir.is_dir():
            stem_low = stem.lower()
            try:
                for sib in list(parent_dir.iterdir()):
                    if sib.is_symlink() or not sib.is_file():
                        continue
                    sib_low = sib.name.lower()
                    if sib_low.endswith(".strm"):
                        continue
                    is_same_stem = (
                        sib_low in (f"{stem_low}.nfo", f"{stem_low}-mediainfo.json")
                        or (sib_low.startswith(f"{stem_low}.") and sib_low.endswith(strm._SIDECAR_SUBTITLE_EXTS))
                        or (
                            sib_low.startswith(stem_low)
                            and sib.suffix.lower() in strm._SIDECAR_IMAGE_EXTS
                            and (
                                sib_low == f"{stem_low}{sib.suffix.lower()}"
                                or sib_low.startswith(f"{stem_low}-")
                            )
                        )
                    )
                    if is_same_stem and _move_to_trash(sib, rel, fp_res):
                        pruned_sidecars += 1
            except OSError as sib_exc:
                logger.debug("移入同名伴随文件跳过 dir=%s err=%s", parent_dir, sib_exc)
    from app.services.dl302_strm_parts.orphan_cleanup import clean_parents

    clean_parents((resolved_target / d for d in removed_dirs), resolved_target)

    rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if pruned_orphans > 0 and rel_prefix is not None:
        eff_root_resolved = eff_strm_root.resolve()
        root_removed_rels = [_join_root_rel(rel_prefix, rel_k) for rel_k in removed_rels]
        root_removed_dirs = sorted({_join_root_rel(rel_prefix, d) for d in removed_dirs if _join_root_rel(rel_prefix, d)})
        try:
            from app.services.dl302_strm_parts.manifest_store import apply_platform_migrate_manifest_delta

            with _INCREMENTAL_MANIFEST_LOCK:
                apply_platform_migrate_manifest_delta(root_dir=eff_root_resolved, mode=eff_mode, removed_rels=root_removed_rels)
        except Exception as exc:
            logger.warning("孤儿清理后更新 STRM Manifest 失败: %s", exc)
        # 同步清理 StrmScrapeItem 索引行（O(Δ) 批量 delete）
        try:
            from sqlalchemy import delete as sa_delete
            from app.models.strm_scrape import StrmScrapeItem

            with SessionLocal() as sdb:
                for start_idx in range(0, len(root_removed_rels), 300):
                    chunk = root_removed_rels[start_idx : start_idx + 300]
                    sdb.execute(sa_delete(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(chunk)))
                sdb.commit()
        except Exception as exc:
            logger.debug("孤儿清理同步删除 StrmScrapeItem 跳过: %s", exc)
        strm.invalidate_strm_prefix_audit_cache()
        if root_removed_dirs:
            try:
                from app.services.dl302_strm_parts.media_refresh import schedule_async_dirty_dir_media_refresh

                with SessionLocal() as mdb:
                    mcfg = strm.load_effective_strm_config(mdb)
                if bool(mcfg.get("strm_auto_refresh_media")):
                    schedule_async_dirty_dir_media_refresh(
                        root_dir=str(eff_root_resolved),
                        changed_dirs=[],
                        removed_dirs=root_removed_dirs,
                        trigger=trigger,
                    )
            except Exception as exc:
                logger.debug("孤儿清理后触发 Emby 局部刷新跳过: %s", exc)

    return {
        "pruned_orphans": pruned_orphans,
        "pruned_sidecars": pruned_sidecars,
        "removed_dirs": sorted(removed_dirs),
        "backup_filename": backup_filename,
    }

def _queue_missing_nfo_tmdb_backfill(*, target_path: Path, eff_strm_root: Path) -> dict[str, Any]:
    """迁移结束后将仍缺 NFO 的作品自动排队到 TMDB 后台异步刮削（支持 STRM 根目录及其任意子目录，如 /strm/115）。"""
    rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if rel_prefix is None:
        return {
            "queued": False,
            "job_id": None,
            "dir_prefix": "",
            "message": f"目标目录不在当前生效的 STRM 根目录（{eff_strm_root.resolve().as_posix()}）内，跳过自动排队 TMDB 补全",
        }
    with SessionLocal() as tdb:
        if not _is_tmdb_configured_for_backfill(tdb):
            return {
                "queued": False,
                "job_id": None,
                "dir_prefix": rel_prefix,
                "message": "未配置 TMDB API Key，已跳过自动排队补全（配置后可在「NFO 与海报刮削」一键补齐）",
            }
    try:
        from app.services.strm_scrape import scraper as strm_scraper

        res = strm_scraper.submit_scrape_job(
            mode="missing_only",
            dir_prefix=(rel_prefix or None),
            download_images=True,
            download_episode_thumbs=False,
            auto_refresh_index=True,
        )
        default_msg = (
            f"已自动排队 TMDB 后台补全缺失 NFO（仅范围：{rel_prefix}）"
            if rel_prefix
            else "已自动排队 TMDB 后台补全缺失 NFO"
        )
        return {
            "queued": bool(res.get("ok")),
            "job_id": res.get("job_id"),
            "dir_prefix": rel_prefix,
            "reused": bool(res.get("reused")),
            "message": str(res.get("message") or default_msg),
        }
    except Exception as exc:
        logger.warning("迁移后自动排队 TMDB 补全缺失 NFO 失败: %s", exc)
        return {
            "queued": False,
            "job_id": None,
            "dir_prefix": rel_prefix,
            "message": f"自动排队 TMDB 补全失败：{exc}",
        }

def _plan_import_metadata_items(
    *,
    all_meta: list[tuple[Path, str, int]],
    target_snap: _TargetStrmSnapshot,
    best_strip: str,
    best_prepend: str,
    only_matched_strm_dirs: bool,
    overwrite_existing: bool,
    effective_action: str,
    collect_plan_paths: bool = False,
    dst_root: Path | None = None,
    cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
    """统一执行模式 2 元数据过滤、剧集父目录/附属子目录命中、已有文件 O(1) 判重与未命中目录归因。"""
    direct_dirs = target_snap.direct_strm_dirs
    show_parents = target_snap.show_parent_dirs
    has_any_target_strm = bool(direct_dirs)

    counts: dict[str, int] = {
        "scanned": len(all_meta),
        "will_import": 0,
        "nfo_count": 0,
        "image_count": 0,
        "subtitle_count": 0,
        "other_meta_count": 0,
        "show_parent_matched_count": 0,
        "companion_subdir_matched_count": 0,
        "skipped_existing": 0,
        "skipped_unmatched_dir": 0,
        "total_bytes": 0,
        "missing_nfo_dirs": 0,
        "orphan_strm_count": 0,
        "orphan_empty_dirs_count": 0,
    }
    samples: list[dict[str, Any]] = []
    planned_nfo_dirs_key: set[str] = set()
    plan_items: list[tuple[Path, str, int]] = []
    unmatched_prefix_counts: Counter[str] = Counter()
    unmatched_prefix_sample_dir: dict[str, str] = {}
    unmatched_dir_samples: list[dict[str, str]] = []
    unmatched_dir_seen: set[str] = set()
    # 缓存目标父目录的边界校验结果（零重复 resolve，每目录仅校验一次）
    validated_dst_parents: dict[str, bool] = {}

    for idx_i, (src_fp, rel, fsize) in enumerate(all_meta):
        if cancel_ev is not None and (idx_i & 1023) == 0 and cancel_ev.is_set():
            raise _PreviewCancelledError()

        mapped_rel = _map_rel_path(rel, best_strip, best_prepend)
        if not _validate_safe_mapped_rel(mapped_rel):
            counts["skipped_unmatched_dir"] += 1
            continue

        mapped_parent = posixpath_dirname(mapped_rel)
        dst_parent_key = _norm_dir_key(mapped_parent)
        match_kind = "all"

        if only_matched_strm_dirs:
            if not has_any_target_strm:
                allowed = False
                match_kind = "unmatched"
            else:
                allowed, match_kind = _is_allowed_metadata_target_dir(
                    dst_parent_key,
                    direct_dirs,
                    show_parents,
                )
            if not allowed:
                counts["skipped_unmatched_dir"] += 1
                src_dir = posixpath_dirname(rel)
                bucket = _extract_unmatched_prefix_bucket(src_dir)
                unmatched_prefix_counts[bucket] += 1
                if bucket not in unmatched_prefix_sample_dir:
                    unmatched_prefix_sample_dir[bucket] = src_dir or "(根目录)"
                src_dir_key = _norm_dir_key(src_dir)
                if len(unmatched_dir_samples) < _MAX_UNMATCHED_SAMPLES and src_dir_key not in unmatched_dir_seen:
                    unmatched_dir_seen.add(src_dir_key)
                    unmatched_dir_samples.append(
                        {
                            "source_dir": src_dir or "(根目录)",
                            "mapped_dir": mapped_parent or "(根目录)",
                            "sample_file": rel.rsplit("/", 1)[-1],
                        }
                    )
                continue

        canonical_rel = _resolve_canonical_target_rel(mapped_rel, target_snap.dir_rel_by_key)
        canonical_parent = posixpath_dirname(canonical_rel)
        canonical_parent_key = _norm_dir_key(canonical_parent)

        if dst_root is not None:
            parent_ok = validated_dst_parents.get(canonical_parent_key)
            if parent_ok is None:
                try:
                    p_abs = (dst_root / Path(canonical_parent)).resolve() if canonical_parent else dst_root
                    parent_ok = (p_abs == dst_root) or is_path_within(p_abs, dst_root, strict_child=True)
                except OSError:
                    parent_ok = False
                validated_dst_parents[canonical_parent_key] = parent_ok
            if not parent_ok:
                counts["skipped_unmatched_dir"] += 1
                continue

        fname = canonical_rel.rsplit("/", 1)[-1]
        if not overwrite_existing:
            existing_set = target_snap.existing_files_by_dir.get(canonical_parent_key)
            if existing_set and _norm_dir_key(fname) in existing_set:
                counts["skipped_existing"] += 1
                continue

        counts["will_import"] += 1
        counts["total_bytes"] += fsize
        if match_kind == "show_parent":
            counts["show_parent_matched_count"] += 1
        elif match_kind == "companion_subdir":
            counts["companion_subdir_matched_count"] += 1

        low_name = fname.lower()
        dot_idx = low_name.rfind(".")
        ext = low_name[dot_idx:] if dot_idx > 0 else ""
        if ext == ".nfo":
            counts["nfo_count"] += 1
            planned_nfo_dirs_key.add(canonical_parent_key)
        elif ext in _METADATA_IMAGE_EXTS:
            counts["image_count"] += 1
        elif ext in _METADATA_SUBTITLE_EXTS:
            counts["subtitle_count"] += 1
        else:
            counts["other_meta_count"] += 1

        if collect_plan_paths:
            plan_items.append((src_fp, canonical_rel, fsize))

        if len(samples) < _MAX_PREVIEW_SAMPLES:
            samples.append(
                {
                    "source_rel": rel,
                    "target_rel": canonical_rel,
                    "size_bytes": fsize,
                    "action": effective_action,
                    "match_kind": match_kind,
                }
            )

    unmatched_top_prefixes = [
        {
            "prefix": pref,
            "count": int(cnt),
            "sample_dir": unmatched_prefix_sample_dir.get(pref, ""),
        }
        for pref, cnt in unmatched_prefix_counts.most_common(_MAX_UNMATCHED_PREFIXES)
    ]

    return {
        "counts": counts,
        "samples": samples,
        "planned_nfo_dirs_key": planned_nfo_dirs_key,
        "plan_items": plan_items,
        "unmatched_top_prefixes": unmatched_top_prefixes,
        "unmatched_dir_samples": unmatched_dir_samples,
    }

def _smooth_stage_percent(base: int, span: int, count: int, half_point: float) -> int:
    if count <= 0:
        return base
    return min(base + span, base + int(span * (1.0 - 1.0 / (1.0 + (count / max(1.0, half_point))))))
