from __future__ import annotations

from datetime import datetime, timezone
import logging
import posixpath
from typing import Any

from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.orm import Session

from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _normalize_parent_path(parent_path: str | None) -> str:
    text = str(parent_path or "").strip() or "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    if text != "/":
        text = text.rstrip("/")
    return text or "/"


def _join_full_path(parent_path: str, name: str) -> str:
    clean_parent = _normalize_parent_path(parent_path)
    clean_name = str(name or "").strip().strip("/")
    if clean_parent == "/":
        return f"/{clean_name}" if clean_name else "/"
    return f"{clean_parent}/{clean_name}" if clean_name else clean_parent


def is_same_or_child_path(parent_path: str | None, child_path: str | None) -> bool:
    parent = _normalize_parent_path(parent_path)
    child = _normalize_parent_path(child_path)
    return child == parent or child.startswith(f"{parent.rstrip('/')}/")


def is_same_or_parent_path(parent_path: str | None, child_path: str | None) -> bool:
    return is_same_or_child_path(parent_path=parent_path, child_path=child_path)


def is_path_excluded(full_path: str | None, excluded_subtrees: list[str] | tuple[str, ...] | set[str] | None) -> bool:
    normalized = _normalize_parent_path(full_path)
    for raw in excluded_subtrees or ():
        excluded = _normalize_parent_path(raw)
        if is_same_or_child_path(parent_path=excluded, child_path=normalized):
            return True
    return False


def _pick_name(payload: dict[str, Any]) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    ).strip()


def _pick_fid(payload: dict[str, Any]) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "").strip()


def _pick_pick_code(payload: dict[str, Any]) -> str | None:
    val = str(
        payload.get("pickcode")
        or payload.get("pick_code")
        or payload.get("pc")
        or ""
    ).strip()
    return val[:128] if val else None


def _pick_content_hash(payload: dict[str, Any]) -> str | None:
    val = str(
        payload.get("content_hash")
        or payload.get("sha1")
        or payload.get("etag")
        or payload.get("md5")
        or payload.get("contentHash")
        or ""
    ).strip()
    return val[:128] if val else None


def _escape_like(text: str) -> str:
    return str(text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _bool_is_dir(payload: dict[str, Any]) -> bool:
    for key in ("is_dir", "dir", "is_folder", "folder", "isFolder"):
        value = payload.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value == 1
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "folder", "dir"}:
                return True
            if normalized in {"0", "false", "no", "file"}:
                return False
    return False


def _pick_size(payload: dict[str, Any]) -> int | None:
    value = payload.get("size")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        logger.debug("lsdir_cache parse size skipped value=%r: %s", value, exc)
        return None


def _pick_children_count(payload: dict[str, Any]) -> int | None:
    if payload.get("include_items") is not None:
        try:
            return int(payload.get("include_items"))
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse include_items skipped: %s", exc)
    for key in ("children_count", "child_count", "child_cnt", "count", "cnt", "total"):
        value = payload.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse %s skipped: %s", key, exc)
            continue
    file_count = None
    dir_count = None
    for key in ("file_count", "file_cnt", "files", "fileCount", "fileCnt", "sub_file_cnt", "subFileCount"):
        value = payload.get(key)
        if value is None:
            continue
        try:
            file_count = int(value)
            break
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse %s skipped: %s", key, exc)
            continue
    for key in ("dir_count", "dir_cnt", "dirs", "dirCount", "dirCnt", "sub_dir_cnt", "subDirCount"):
        value = payload.get(key)
        if value is None:
            continue
        try:
            dir_count = int(value)
            break
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse %s skipped: %s", key, exc)
            continue
    if file_count is None and dir_count is None:
        return None
    return int((file_count or 0) + (dir_count or 0))


def _parse_remote_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1_000_000_000_000:
            ts = ts / 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError) as exc:
            logger.debug("lsdir_cache parse timestamp skipped ts=%r: %s", ts, exc)
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        try:
            return _parse_remote_datetime(int(text))
        except ValueError as exc:
            logger.debug("lsdir_cache parse digit datetime skipped: %s", exc)
            return None
    normalized = text.replace("Z", "+00:00")
    for candidate in (normalized, normalized.replace(" ", "T", 1)):
        try:
            return datetime.fromisoformat(candidate)
        except ValueError as exc:
            logger.debug("lsdir_cache parse iso datetime skipped candidate=%r: %s", candidate, exc)
            continue
    return None


def normalize_lsdir_items(parent_path: str, items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    normalized_parent = _normalize_parent_path(parent_path)
    result: list[dict[str, Any]] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        fid = _pick_fid(raw)
        name = _pick_name(raw)
        if not fid or not name:
            continue
        is_dir = _bool_is_dir(raw)
        result.append(
            {
                "fid": fid,
                "pick_code": _pick_pick_code(raw),
                "content_hash": _pick_content_hash(raw),
                "name": name,
                "is_dir": is_dir,
                "size": _pick_size(raw),
                "children_count": _pick_children_count(raw),
                "updated_at_remote": _parse_remote_datetime(
                    raw.get("updated_at") or raw.get("update_time") or raw.get("mtime") or raw.get("modified_at")
                ),
                "full_path": _join_full_path(normalized_parent, name),
            }
        )
    return result


def delete_drive_account_lsdir_cache_by_account(db: Session, account_id: int) -> int:
    res = db.execute(delete(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == int(account_id)))
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def delete_drive_account_lsdir_cache_by_path(db: Session, *, account_id: int, full_path: str) -> int:
    path = _normalize_parent_path(full_path)
    if path == "/":
        return 0
    res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.full_path == path,
        )
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def delete_drive_account_lsdir_cache_subtree_by_path(db: Session, *, account_id: int, full_path: str) -> int:
    path = _normalize_parent_path(full_path)
    if path == "/":
        return 0
    # v2.50.0 (B-12): 转义 SQL LIKE 通配符（_ / % / \），严禁删 /影视/2024_Temp 时波及兄弟目录 /影视/2024-Temp
    like_prefix = f"{_escape_like(path)}/%"
    res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            (DriveAccountLsdirCache.full_path == path)
            | (DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\")),
        )
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def _delete_drive_account_lsdir_cache_descendants_by_path(db: Session, *, account_id: int, full_path: str) -> int:
    path = _normalize_parent_path(full_path)
    if path == "/":
        return 0
    like_prefix = f"{_escape_like(path)}/%"
    res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"),
        )
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def _delete_drive_account_lsdir_cache_duplicates_by_fid(
    db: Session,
    *,
    account_id: int,
    fid_to_full_path: dict[str, str],
) -> None:
    if not fid_to_full_path:
        return
    fid_keys = list(fid_to_full_path.keys())
    rows: list[DriveAccountLsdirCache] = []
    for start_idx in range(0, len(fid_keys), 300):
        chunk = fid_keys[start_idx : start_idx + 300]
        rows.extend(
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.fid.in_(chunk),
                )
            )
            .scalars()
            .all()
        )
    for row in rows:
        target_path = fid_to_full_path.get(str(row.fid or ""))
        current_path = str(row.full_path or "")
        if not target_path or current_path == target_path:
            continue
        if bool(getattr(row, "is_dir", False)):
            delete_drive_account_lsdir_cache_subtree_by_path(
                db,
                account_id=int(account_id),
                full_path=current_path,
            )
        else:
            delete_drive_account_lsdir_cache_by_path(
                db,
                account_id=int(account_id),
                full_path=current_path,
            )


def _migrate_renamed_directory_descendants(
    db: Session,
    *,
    account_id: int,
    old_full_path: str,
    new_full_path: str,
) -> int:
    """v2.46.1: 目录改名时批量迁移后代路径前缀，避免整棵 PB 子树被删除重建。"""
    old_norm = _normalize_parent_path(old_full_path)
    new_norm = _normalize_parent_path(new_full_path)
    if old_norm == "/" or new_norm == "/" or old_norm == new_norm:
        return 0
    like_prefix = f"{_escape_like(old_norm)}/%"
    old_prefix_with_slash = f"{old_norm}/"
    migrated = 0
    last_id = 0
    while True:
        batch = (
            db.execute(
                select(DriveAccountLsdirCache)
                .where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.id > last_id,
                    DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"),
                )
                .order_by(DriveAccountLsdirCache.id.asc())
                .limit(500)
            )
            .scalars()
            .all()
        )
        if not batch:
            break
        last_id = int(batch[-1].id)
        candidate_new_paths = [
            f"{new_norm}/{str(r.full_path)[len(old_prefix_with_slash):]}"
            for r in batch
            if str(r.full_path or "").startswith(old_prefix_with_slash)
        ]
        existing_targets: set[str] = set()
        for start_idx in range(0, len(candidate_new_paths), 300):
            chunk = candidate_new_paths[start_idx : start_idx + 300]
            existing_targets.update(
                str(p)
                for p in db.execute(
                    select(DriveAccountLsdirCache.full_path).where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        DriveAccountLsdirCache.full_path.in_(chunk),
                    )
                )
                .scalars()
                .all()
            )
        for row in batch:
            cur = str(row.full_path or "")
            if not cur.startswith(old_prefix_with_slash):
                continue
            target_path = f"{new_norm}/{cur[len(old_prefix_with_slash):]}"
            if target_path in existing_targets:
                db.delete(row)
            else:
                row.full_path = target_path
                existing_targets.add(target_path)
                migrated += 1
        db.flush()
    return migrated


def _list_drive_account_lsdir_direct_children_by_path(
    db: Session,
    *,
    account_id: int,
    parent_path: str,
) -> list[DriveAccountLsdirCache]:
    normalized_parent = _normalize_parent_path(parent_path)
    if normalized_parent == "/":
        # v2.46.1: 仅查询顶层直系子项，禁止全表拉取 PB 级账户缓存
        rows = (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.like("/%"),
                    ~DriveAccountLsdirCache.full_path.like("/%/%"),
                )
            )
            .scalars()
            .all()
        )
    else:
        like_prefix = f"{_escape_like(normalized_parent)}/%"
        nested_prefix = f"{_escape_like(normalized_parent)}/%/%"
        rows = (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"),
                    ~DriveAccountLsdirCache.full_path.like(nested_prefix, escape="\\"),
                )
            )
            .scalars()
            .all()
        )
    result: list[DriveAccountLsdirCache] = []
    for row in rows:
        full_path = _normalize_parent_path(getattr(row, "full_path", None))
        if _normalize_parent_path(posixpath.dirname(full_path) or "/") != normalized_parent:
            continue
        result.append(row)
    return result


def _list_drive_account_lsdir_rows_for_upsert(
    db: Session,
    *,
    account_id: int,
    full_paths: list[str] | None,
    fids: list[str] | None,
) -> list[DriveAccountLsdirCache]:
    path_values = list(dict.fromkeys(str(item or "").strip() for item in (full_paths or []) if str(item or "").strip()))
    fid_values = list(dict.fromkeys(str(item or "").strip() for item in (fids or []) if str(item or "").strip()))
    if not path_values and not fid_values:
        return []
    # v2.46.1: 按 300 切片分批查询，杜绝单目录超千文件触发 SQLite SQL 变量上限
    seen_ids: set[int] = set()
    out: list[DriveAccountLsdirCache] = []
    for start_idx in range(0, len(path_values), 300):
        chunk = path_values[start_idx : start_idx + 300]
        for row in (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.in_(chunk),
                )
            )
            .scalars()
            .all()
        ):
            rid = int(row.id)
            if rid not in seen_ids:
                seen_ids.add(rid)
                out.append(row)
    for start_idx in range(0, len(fid_values), 300):
        chunk = fid_values[start_idx : start_idx + 300]
        for row in (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.fid.in_(chunk),
                )
            )
            .scalars()
            .all()
        ):
            rid = int(row.id)
            if rid not in seen_ids:
                seen_ids.add(rid)
                out.append(row)
    return out


def _delete_stale_lsdir_subtrees(
    db: Session,
    *,
    account_id: int,
    stale_ids: list[int],
    stale_exact_paths: set[str],
    stale_subtree_roots: set[str],
    use_binary_range: bool,
) -> None:
    if stale_ids:
        for start_idx in range(0, len(stale_ids), 500):
            chunk = stale_ids[start_idx : start_idx + 500]
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.id.in_(chunk),
                )
            )
    if stale_exact_paths:
        exact_list = sorted(stale_exact_paths)
        for start_idx in range(0, len(exact_list), 300):
            chunk = exact_list[start_idx : start_idx + 300]
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.in_(chunk),
                )
            )
    for root_path in sorted(stale_subtree_roots):
        norm_root = _normalize_parent_path(root_path)
        if norm_root == "/":
            continue
        if use_binary_range:
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path > f"{norm_root}/",
                    DriveAccountLsdirCache.full_path < f"{norm_root}0",
                )
            )
        else:
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.like(f"{_escape_like(norm_root)}/%", escape="\\"),
                )
            )


def _reclaim_stale_children_in_lsdir_cache(
    db: Session,
    *,
    account_id: int,
    normalized_parent: str,
    active_direct_paths: set[str],
    active_dir_paths: set[str],
    pre_parent_rows: list[tuple[int, str, bool]],
) -> None:
    """v2.46.2: O(D log N) B-tree 跳扫差集回收，彻底根治 PB 级大库单目录全表扫描导致的 DB 锁卡死。

    - Phase 1: 通过 (account_id, parent_fid) 复合索引 O(K) 对比直系子项（SQLite/MySQL 均 <0.2ms）。
    - Phase 2 (SQLite BINARY 排序): 在 (account_id, full_path) 唯一 B-tree 索引上做跳扫（LIMIT 1 步进），
      遇有效子目录直接 `>= first_child + "0"` 一次跳过其下全部十万级后代，同时 100% 清理缺目录行的深层孤儿。
    - Phase 2 (MySQL 8.0): 常规稳态扫盘由 Phase 1 完成；仅当该 parent_fid 此前无缓存行（首扫/目录重建/历史孤儿）
      时按游标分页补扫差集。
    """
    stale_ids: list[int] = []
    stale_exact_paths: set[str] = set()
    stale_subtree_roots: set[str] = set()
    parent_prefix = "/" if normalized_parent == "/" else f"{normalized_parent}/"

    # Phase 1: 索引直系子项差集（双库通用 O(K)）
    for row_id, raw_path, was_dir in pre_parent_rows:
        rp = _normalize_parent_path(raw_path)
        if rp == normalized_parent:
            continue
        if normalized_parent != "/" and not rp.startswith(parent_prefix):
            continue
        if rp not in active_direct_paths:
            stale_ids.append(int(row_id))
            if bool(was_dir):
                stale_subtree_roots.add(rp)
        elif bool(was_dir) and rp not in active_dir_paths:
            stale_subtree_roots.add(rp)

    bind = db.bind
    dialect_name = str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    use_binary_range = dialect_name == "sqlite"

    if use_binary_range:
        # Phase 2 (SQLite): (account_id, full_path) B-tree 跳扫，单次索引寻址跳过整个有效子树
        upper_bound = "0" if normalized_parent == "/" else f"{normalized_parent}0"
        cursor = parent_prefix
        inclusive = False
        max_steps = 200_000
        for _ in range(max_steps):
            lower_cond = (
                DriveAccountLsdirCache.full_path >= cursor
                if inclusive
                else DriveAccountLsdirCache.full_path > cursor
            )
            raw_found = db.execute(
                select(DriveAccountLsdirCache.full_path)
                .where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    lower_cond,
                    DriveAccountLsdirCache.full_path < upper_bound,
                )
                .order_by(DriveAccountLsdirCache.full_path.asc())
                .limit(1)
            ).scalar_one_or_none()
            if raw_found is None:
                break
            raw_text = str(raw_found)
            row_path = _normalize_parent_path(raw_text)
            if row_path == normalized_parent:
                cursor = raw_text
                inclusive = False
                continue
            if normalized_parent == "/":
                rel = row_path.lstrip("/")
                first_seg = rel.split("/", 1)[0]
                first_child_path = f"/{first_seg}" if first_seg else "/"
            else:
                if not row_path.startswith(parent_prefix):
                    cursor = raw_text
                    inclusive = False
                    continue
                rel = row_path[len(parent_prefix):]
                first_seg = rel.split("/", 1)[0]
                first_child_path = f"{normalized_parent}/{first_seg}" if first_seg else normalized_parent

            if row_path == first_child_path:
                if first_child_path not in active_direct_paths:
                    stale_exact_paths.add(first_child_path)
                    stale_subtree_roots.add(first_child_path)
                elif first_child_path not in active_dir_paths:
                    stale_subtree_roots.add(first_child_path)
                cursor = raw_text
                inclusive = False
            else:
                if first_child_path not in active_direct_paths:
                    stale_exact_paths.add(first_child_path)
                    stale_subtree_roots.add(first_child_path)
                elif first_child_path not in active_dir_paths:
                    stale_subtree_roots.add(first_child_path)
                # 跳越 first_child_path/ 下全部后代：'/' (0x2F) < '0' (0x30)，严格单调前进
                next_jump = f"{first_child_path}0"
                if next_jump > raw_text:
                    cursor = next_jump
                    inclusive = True
                else:
                    cursor = raw_text
                    inclusive = False

        _delete_stale_lsdir_subtrees(
            db,
            account_id=int(account_id),
            stale_ids=stale_ids,
            stale_exact_paths=stale_exact_paths,
            stale_subtree_roots=stale_subtree_roots,
            use_binary_range=True,
        )
        return

    # MySQL / 其他方言：先执行 Phase 1 删除；仅当该 parent_fid 尚无存量直系记录（首扫/目录重建）时补做一次孤儿回收
    if not pre_parent_rows:
        like_prefix = f"{_escape_like(normalized_parent)}/%" if normalized_parent != "/" else None
        last_scan_id = 0
        while True:
            stmt = select(DriveAccountLsdirCache.id, DriveAccountLsdirCache.full_path).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.id > last_scan_id,
            )
            if like_prefix is not None:
                stmt = stmt.where(DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"))
            proj_batch = db.execute(stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(2000)).all()
            if not proj_batch:
                break
            last_scan_id = int(proj_batch[-1][0])
            for row_id, raw_full_path in proj_batch:
                row_path = _normalize_parent_path(raw_full_path)
                if row_path == normalized_parent:
                    continue
                if normalized_parent == "/":
                    rel = row_path.lstrip("/")
                    first_seg = rel.split("/", 1)[0]
                    first_child_path = f"/{first_seg}" if first_seg else "/"
                else:
                    if not row_path.startswith(parent_prefix):
                        continue
                    rel = row_path[len(parent_prefix):]
                    first_seg = rel.split("/", 1)[0]
                    first_child_path = f"{normalized_parent}/{first_seg}" if first_seg else normalized_parent
                if first_child_path not in active_direct_paths:
                    stale_ids.append(int(row_id))
                elif row_path != first_child_path and first_child_path not in active_dir_paths:
                    stale_ids.append(int(row_id))

    _delete_stale_lsdir_subtrees(
        db,
        account_id=int(account_id),
        stale_ids=stale_ids,
        stale_exact_paths=stale_exact_paths,
        stale_subtree_roots=stale_subtree_roots,
        use_binary_range=False,
    )


def upsert_drive_account_lsdir_items(
    db: Session,
    *,
    account_id: int,
    drive_type: str | None,
    parent_fid: str,
    parent_path: str,
    items: list[dict[str, Any]] | None,
    scanned_at: datetime | None = None,
    prune_missing: bool = True,
) -> list[dict[str, Any]]:
    now = scanned_at or _utcnow()
    deduped_items: dict[str, dict[str, Any]] = {}
    for item in normalize_lsdir_items(parent_path, items):
        deduped_items[str(item["full_path"])] = item
    normalized_items = list(deduped_items.values())
    current_paths = [item["full_path"] for item in normalized_items]
    current_fids = [str(item["fid"]) for item in normalized_items if str(item.get("fid") or "").strip()]
    current_paths_by_fid = {str(item["fid"]): str(item["full_path"]) for item in normalized_items if str(item.get("fid") or "").strip()}
    parent_fid_str = str(parent_fid or "")

    # v2.46.2: 写前经 (account_id, parent_fid) 复合索引捕获既有直系子项快照，供 O(K) 差集回收
    pre_parent_rows: list[tuple[int, str, bool]] = (
        [
            (int(rid), str(fp), bool(is_d))
            for rid, fp, is_d in db.execute(
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.is_dir,
                ).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.parent_fid == parent_fid_str,
                )
            ).all()
        ]
        if (prune_missing and parent_fid_str.strip())
        else []
    )

    existing_candidates = _list_drive_account_lsdir_rows_for_upsert(
        db,
        account_id=int(account_id),
        full_paths=current_paths,
        fids=current_fids,
    )
    existing_map = {str(row.full_path): row for row in existing_candidates}
    existing_by_fid = {str(row.fid): row for row in existing_candidates if str(getattr(row, "fid", "") or "").strip()}
    renamed_directory_pairs: dict[str, str] = {}

    for item in normalized_items:
        row = existing_map.get(item["full_path"])
        if row is None:
            row = existing_by_fid.get(str(item["fid"]))
            if row is not None:
                old_full_path = str(row.full_path or "")
                if old_full_path and old_full_path != str(item["full_path"]) and bool(getattr(row, "is_dir", False)):
                    renamed_directory_pairs[old_full_path] = str(item["full_path"])
                if old_full_path:
                    existing_map.pop(old_full_path, None)
                existing_map[str(item["full_path"])] = row
        if row is None:
            row = DriveAccountLsdirCache(
                account_id=int(account_id),
                full_path=item["full_path"],
                fid=item["fid"],
                name=item["name"],
            )
            db.add(row)
            existing_map[str(item["full_path"])] = row
        row.account_id = int(account_id)
        row.drive_type = str(drive_type or "").strip() or None
        if parent_fid_str or prune_missing or not getattr(row, "parent_fid", None):
            row.parent_fid = parent_fid_str
        row.fid = str(item["fid"])
        if item.get("pick_code"):
            row.pick_code = str(item["pick_code"])[:128]
        if item.get("content_hash"):
            row.content_hash = str(item["content_hash"])[:128]
        row.full_path = str(item["full_path"])
        row.name = str(item["name"])
        row.is_dir = bool(item["is_dir"])
        row.size = item["size"]
        row.updated_at_remote = item["updated_at_remote"]
        row.children_count = item["children_count"]
        row.scanned_at = now

    db.flush()

    for old_full_path, new_full_path in sorted(renamed_directory_pairs.items()):
        _migrate_renamed_directory_descendants(
            db,
            account_id=int(account_id),
            old_full_path=old_full_path,
            new_full_path=new_full_path,
        )
    _delete_drive_account_lsdir_cache_duplicates_by_fid(
        db,
        account_id=int(account_id),
        fid_to_full_path=current_paths_by_fid,
    )

    if prune_missing:
        normalized_parent = _normalize_parent_path(parent_path)
        active_direct_paths = {_normalize_parent_path(p) for p in current_paths}
        active_dir_paths = {
            _normalize_parent_path(item["full_path"])
            for item in normalized_items
            if bool(item.get("is_dir"))
        }
        _reclaim_stale_children_in_lsdir_cache(
            db,
            account_id=int(account_id),
            normalized_parent=normalized_parent,
            active_direct_paths=active_direct_paths,
            active_dir_paths=active_dir_paths,
            pre_parent_rows=pre_parent_rows,
        )

    db.flush()
    return normalized_items


def get_drive_account_lsdir_cache_freshness(db: Session, *, account_id: int) -> dict[str, Any]:
    latest = (
        db.execute(
            select(
                func.max(DriveAccountLsdirCache.scanned_at),
                func.count(DriveAccountLsdirCache.id),
            ).where(DriveAccountLsdirCache.account_id == int(account_id))
        )
        .one()
    )
    scanned_at, total = latest
    return {
        "account_id": int(account_id),
        "scanned_at": scanned_at,
        "has_entries": bool(total),
        "total": int(total or 0),
    }


def get_drive_account_lsdir_cache_subtree_freshness(db: Session, *, account_id: int, full_path: str) -> dict[str, Any]:
    normalized_path = _normalize_parent_path(full_path)
    if normalized_path == "/":
        return get_drive_account_lsdir_cache_freshness(db, account_id=int(account_id))

    like_prefix = f"{_escape_like(normalized_path)}/%"
    latest = (
        db.execute(
            select(
                func.max(DriveAccountLsdirCache.scanned_at),
                func.count(DriveAccountLsdirCache.id),
            ).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                (DriveAccountLsdirCache.full_path == normalized_path)
                | (DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\")),
            )
        )
        .one()
    )
    scanned_at, total = latest
    return {
        "account_id": int(account_id),
        "full_path": normalized_path,
        "scanned_at": scanned_at,
        "has_entries": bool(total),
        "total": int(total or 0),
    }


def get_drive_account_lsdir_cache_subtree_stats(db: Session, *, account_id: int, full_path: str) -> dict[str, Any]:
    normalized_path = _normalize_parent_path(full_path)
    filters = [DriveAccountLsdirCache.account_id == int(account_id)]
    if normalized_path != "/":
        like_prefix = f"{_escape_like(normalized_path)}/%"
        filters.append(
            (DriveAccountLsdirCache.full_path == normalized_path)
            | (DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"))
        )

    scanned_at, entry_total, file_total, dir_total = (
        db.execute(
            select(
                func.max(DriveAccountLsdirCache.scanned_at),
                func.count(DriveAccountLsdirCache.id),
                func.coalesce(func.sum(case((DriveAccountLsdirCache.is_dir.is_(False), 1), else_=0)), 0),
                func.coalesce(func.sum(case((DriveAccountLsdirCache.is_dir.is_(True), 1), else_=0)), 0),
            ).where(*filters)
        )
        .one()
    )
    return {
        "account_id": int(account_id),
        "full_path": normalized_path,
        "scanned_at": scanned_at,
        "entry_total": int(entry_total or 0),
        "file_total": int(file_total or 0),
        "dir_total": int(dir_total or 0),
    }
