"""手动刮削两个入口共用的路径校验和 STRM 索引匹配。"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import validate_local_organize_path
from app.core.path_utils import escape_like
from app.models.drive_account import DriveAccount
from app.models.strm_scrape import StrmScrapeItem
from app.services.delete_protection import collect_protected_roots, norm_cloud_path

_ROOT_ERROR = "安全限制：禁止对 STRM 根目录或网盘根目录执行一键批量刮削，请选择具体作品或子目录"


def validate_scrape_paths(
    db: Session, paths: list[str], *, root: Path, storage_kind: str, tmdb_id: int | None,
    account_id: int | None, account_name: str,
) -> None:
    """整批校验必须早于刷新索引，避免先改写部分作品再发现危险目标。"""
    if storage_kind == "local":
        root = root.resolve()
        account_dirs = None
        for path in paths:
            candidate = Path(path).resolve()
            if candidate == root:
                raise bad_request("VALIDATION_ERROR", _ROOT_ERROR)
            if tmdb_id and candidate.parent == root and candidate.is_dir():
                from app.services.dl302_strm import _sanitize_path_segment

                if account_dirs is None:
                    account_dirs = {_sanitize_path_segment(name).casefold()
                                    for name in db.scalars(select(DriveAccount.name))}
                if candidate.name.casefold() in account_dirs:
                    raise bad_request("VALIDATION_ERROR", _ROOT_ERROR)
        return

    targets = {norm_cloud_path(path).casefold() for path in paths}
    if "/" in targets:
        raise bad_request("VALIDATION_ERROR", _ROOT_ERROR)
    if tmdb_id:
        from app.services.dl302_settings import normalize_account_posix_paths
        from app.services.drive_accounts import resolve_drive_account_config

        roots = collect_protected_roots(db, account_id=account_id, account_name=account_name)
        protected = {row["path"].casefold() for row in roots}
        if account_name:
            protected.add(norm_cloud_path(account_name).casefold())
        stmt = select(DriveAccount)
        if account_id:
            stmt = stmt.where(DriveAccount.id == account_id)
        elif account_name:
            stmt = stmt.where(DriveAccount.name == account_name)
        for account in db.scalars(stmt):
            cfg = resolve_drive_account_config(account)
            protected.add(norm_cloud_path(account.name).casefold())
            for key in ("strm_scan_path", "lsdir_cache_path", "default_library_root", "extra_library_roots", "default_transfer_dir"):
                protected.update(norm_cloud_path(p).casefold() for p in normalize_account_posix_paths(cfg.get(key)))
        if targets & protected:
            raise bad_request("VALIDATION_ERROR", _ROOT_ERROR)


def match_scrape_items(
    db: Session, paths: list[str], *, root: Path, storage_kind: str, is_dirs: list[bool] | None,
) -> list[StrmScrapeItem]:
    from app.services import organize_records

    root = root.resolve()
    matched: set[str] = set()
    records = []
    for idx, path in enumerate(paths):
        if storage_kind == "local":
            try:
                validate_local_organize_path(path, field_name="paths")
            except ValueError as exc:
                raise bad_request("VALIDATION_ERROR", "请选择允许访问的本地作品目录或文件") from exc
            candidate = Path(path).resolve()
            if candidate.is_relative_to(root):
                rel = candidate.relative_to(root).as_posix()
                if not rel or rel == ".":
                    raise bad_request("VALIDATION_ERROR", _ROOT_ERROR)
                if candidate.is_dir():
                    stmt = select(StrmScrapeItem.rel_path).where(or_(
                        StrmScrapeItem.dir_rel == rel,
                        StrmScrapeItem.dir_rel.like(f"{escape_like(rel)}/%", escape="\\"),
                    ))
                    matched.update(db.scalars(stmt.limit(500)))
                else:
                    matched.add(rel)
                continue
        is_dir = bool(is_dirs and idx < len(is_dirs) and is_dirs[idx])
        record = {"target_path": path, "origin_path": path, "is_dir": is_dir}
        records.append(record)
        if not is_dir:
            records.append({**record, "is_dir": True})

    if records:
        for hit in organize_records.find_matching_strm_files(db, records):
            resolved = hit.resolve()
            if resolved.is_relative_to(root):
                matched.add(resolved.relative_to(root).as_posix())

    rels = sorted(matched)
    items = {}
    for offset in range(0, len(rels), 200):
        stmt = select(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(rels[offset:offset + 200]))
        items.update((item.id, item) for item in db.scalars(stmt))
    return list(items.values())
