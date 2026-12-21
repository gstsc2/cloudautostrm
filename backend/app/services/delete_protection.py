"""v3.3.1 (WP-A / INV-51 & INV-52): 动态受保护目录闭环、10 盘删除安全矩阵、递归影响聚合与云盘删除后同步。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import posixpath
from typing import Any, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, bad_request
from app.core.net_safety import get_allowed_local_roots, is_path_within
from app.core.path_utils import escape_like
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource

logger = logging.getLogger(__name__)

MAX_DELETE_BATCH = 50
STATIC_PROTECTED_CLOUD_ROOTS: tuple[tuple[str, str], ...] = (
    ("/", "网盘根目录"),
    ("/媒体库", "系统默认媒体库根目录"),
    ("/转存目录", "系统默认转存根目录"),
    ("/冗余", "系统默认冗余隔离区根目录"),
    ("/来自：分享", "系统默认分享转存目录"),
    ("/_回收", "系统软删除隔离区根目录"),
)
_STATIC_ROOT_SET = {p.casefold() for p, _ in STATIC_PROTECTED_CLOUD_ROOTS}
_HARD_PROPAGATE_CODES = frozenset({"DRIVE_TRASH_PROTECTED_PATH", "DRIVE_TRASH_UNSUPPORTED", "DRIVE_TRASH_LIMIT_EXCEEDED"})


def norm_cloud_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return "/"
    norm = posixpath.normpath("/" + text.lstrip("/"))
    return "/" if norm in (".", "/") else norm.rstrip("/")


def _parse_extra_roots(raw_val: Any) -> list[str]:
    if not raw_val:
        return []
    if isinstance(raw_val, (list, tuple, set)):
        return [str(x or "").strip() for x in raw_val if str(x or "").strip()]
    if isinstance(raw_val, str):
        return [line.strip() for line in raw_val.replace(",", "\n").splitlines() if line.strip()]
    return []


def collect_protected_roots(
    db: Session,
    *,
    storage_kind: str = "cloud",
    account_id: int | None = None,
    account_name: str = "",
) -> list[dict[str, str]]:
    """按 `(storage_kind, account_id)` 严格隔离动态聚合受保护目录根清单（INV-51）。"""
    roots: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(raw_path: Any, reason: str, *, local: bool = False, dynamic: bool = True) -> None:
        val = str(raw_path or "").strip()
        if not val:
            return
        if local:
            try:
                norm = str(Path(val).resolve())
            except OSError as exc:
                logger.debug("delete_protection resolve local root skipped path=%s err=%s", val, exc)
                return
        else:
            norm = norm_cloud_path(val)
        key = norm.casefold()
        if key not in seen:
            seen.add(key)
            roots.append({"path": norm, "reason": reason, "dynamic": "1" if dynamic else "0"})

    if storage_kind == "local":
        from app.services.file_manager import collect_authorized_local_roots

        for item in collect_authorized_local_roots(db):
            _add(item.get("path"), "授权本地存储根目录", local=True)
        for p in get_allowed_local_roots():
            _add(str(p), "系统授权本地根目录", local=True)
        local_sources = db.execute(select(MonitorSource).where(MonitorSource.source_type == "local")).scalars().all()
        local_src_ids = [int(src.id) for src in local_sources]
        for src in local_sources:
            _add(src.dir_path, f"本地监控源目录（{src.name}）", local=True)
        if local_src_ids:
            for task in db.execute(select(MonitorOrganizeTask).where(MonitorOrganizeTask.source_id.in_(local_src_ids))).scalars().all():
                _add(task.target_root, f"本地整理目标根目录（{task.name}）", local=True)
        return roots

    for spath, sreason in STATIC_PROTECTED_CLOUD_ROOTS:
        _add(spath, sreason, dynamic=False)

    acc: DriveAccount | None = db.get(DriveAccount, int(account_id)) if account_id else None
    if acc is None and account_name:
        acc = db.execute(select(DriveAccount).where(DriveAccount.name == account_name)).scalars().first()
    if acc is None:
        return roots

    if acc.config_json:
        try:
            cfg = json.loads(str(acc.config_json or "{}"))
            if isinstance(cfg, dict):
                _add(cfg.get("default_transfer_dir"), f"账号「{acc.name}」默认转存目录")
                _add(cfg.get("default_library_root"), f"账号「{acc.name}」默认媒体库根目录")
                for extra_r in _parse_extra_roots(cfg.get("extra_library_roots")):
                    _add(extra_r, f"账号「{acc.name}」额外媒体库根目录")
        except (ValueError, TypeError) as exc:
            logger.warning("delete_protection invalid config acc=%s err=%s", acc.id, type(exc).__name__)

        from app.services.dl302_settings import extract_dl302_strm_scan_base_paths, extract_dl302_static_cache_base_path
        for extract in (extract_dl302_strm_scan_base_paths, extract_dl302_static_cache_base_path):
            try:
                value = extract(acc)
                for root in value if isinstance(value, (list, tuple)) else [value]:
                    if root:
                        _add(root, f"账号「{acc.name}」扫描根目录")
            except (ValueError, TypeError) as exc:
                logger.warning("delete_protection invalid %s acc=%s err=%s", extract.__name__, acc.id, type(exc).__name__)

    from app.services.monitor_organize.redundant import get_effective_custom_redundant_root_for_account

    custom_red = get_effective_custom_redundant_root_for_account(db, int(acc.id))
    if custom_red:
        _add(custom_red, f"账号「{acc.name}」冗余隔离区根目录")

    sources = db.execute(
        select(MonitorSource).where(MonitorSource.source_type != "local", MonitorSource.account_name == acc.name)
    ).scalars().all()
    src_ids = [int(src.id) for src in sources]
    for src in sources:
        _add(src.dir_path, f"监控源根目录（{src.name}）")
    if src_ids:
        for task in db.execute(select(MonitorOrganizeTask).where(MonitorOrganizeTask.source_id.in_(src_ids))).scalars().all():
            _add(task.target_root, f"整理任务目标根目录（{task.name}）")
    return roots


def find_protected_delete_conflicts(
    db: Session,
    *,
    storage_kind: str = "cloud",
    account_id: int | None = None,
    account_name: str = "",
    paths: Sequence[str] = (),
) -> list[dict[str, str]]:
    """校验待删路径是否命中受保护根目录或其任意祖先（不依赖 is_dir，云盘 casefold，本地 resolve+is_path_within）。"""
    clean_paths = [str(p or "").strip() for p in paths if str(p or "").strip()]
    if not clean_paths:
        return []
    protected = collect_protected_roots(db, storage_kind=storage_kind, account_id=account_id, account_name=account_name)
    conflicts: list[dict[str, str]] = []
    if storage_kind == "local":
        prot_resolved: list[tuple[Path, str, str]] = []
        for item in protected:
            try:
                prot_resolved.append((Path(item["path"]).resolve(), item["path"], item["reason"]))
            except OSError as exc:
                logger.debug("delete_protection resolve protected path skipped path=%s err=%s", item["path"], exc)
                continue
        for raw_p in clean_paths:
            try:
                del_res = Path(raw_p).resolve()
            except OSError as exc:
                logger.debug("delete_protection resolve target path skipped path=%s err=%s", raw_p, exc)
                continue
            if del_res == Path(del_res.anchor):
                conflicts.append({"path": raw_p, "protected_root": str(del_res), "reason": "系统磁盘根目录"})
                continue
            for prot_res, prot_str, reason in prot_resolved:
                if del_res == prot_res or is_path_within(prot_res, del_res, strict_child=True):
                    conflicts.append({"path": raw_p, "protected_root": prot_str, "reason": reason})
                    break
        return conflicts

    prot_pairs = [(norm_cloud_path(item["path"]), item["reason"]) for item in protected]
    for raw_p in clean_paths:
        del_p = norm_cloud_path(raw_p)
        if del_p == "/":
            conflicts.append({"path": del_p, "protected_root": "/", "reason": "网盘根目录"})
            continue
        del_cf = del_p.casefold()
        for prot_p, reason in prot_pairs:
            if prot_p == "/":
                continue
            prot_cf = prot_p.casefold()
            if del_cf == prot_cf or prot_cf.startswith(del_cf + "/"):
                conflicts.append({"path": del_p, "protected_root": prot_p, "reason": reason})
                break
    return conflicts


def assert_no_protected_delete_conflicts(
    db: Session,
    *,
    storage_kind: str = "cloud",
    account_id: int | None = None,
    account_name: str = "",
    paths: Sequence[str] = (),
) -> None:
    conflicts = find_protected_delete_conflicts(
        db, storage_kind=storage_kind, account_id=account_id, account_name=account_name, paths=paths
    )
    if conflicts:
        c = conflicts[0]
        raise bad_request(
            "DRIVE_TRASH_PROTECTED_PATH",
            f"安全限制：禁止删除受保护目录或其上级目录 {c['path']}（命中受保护根：{c['protected_root']} · {c['reason']}）",
        )


def validate_trash_targets_protected(
    db: Session,
    *,
    account_id: int,
    targets: Sequence[dict[str, Any]],
    adapter: Any = None,
) -> None:
    """INV-51: 对 `trash_drive_files` 解析后的全部 targets 做二次受保护目录校验，含裸 fid Fail-Closed 保护。"""
    resolved_paths: list[str] = []
    unresolved_fids: list[str] = []
    for t in targets:
        p = str(t.get("path") or "").strip()
        if p:
            resolved_paths.append(p)
        else:
            fid_s = str(t.get("fid") or "").strip()
            if fid_s and adapter is not None and hasattr(adapter, "resolve_path_by_fid"):
                try:
                    rev = str(adapter.resolve_path_by_fid(fid_s) or "").strip()
                    if rev:
                        t["path"] = norm_cloud_path(rev)
                        resolved_paths.append(t["path"])
                        continue
                except Exception as exc:
                    logger.debug("validate_trash_targets_protected resolve_path_by_fid failed fid=%s: %s", fid_s, exc)
            if fid_s:
                unresolved_fids.append(fid_s)
    if resolved_paths:
        assert_no_protected_delete_conflicts(db, storage_kind="cloud", account_id=account_id, paths=resolved_paths)
    if unresolved_fids:
        roots = collect_protected_roots(db, storage_kind="cloud", account_id=account_id)
        if roots:
            raise bad_request(
                "DRIVE_TRASH_PROTECTED_PATH",
                f"安全限制：无法反解待删对象路径（fid={unresolved_fids[0]}），且当前账号存在受保护目录，已保守拦截",
            )


def resolve_delete_safety_meta(drive_types: Sequence[str]) -> dict[str, Any]:
    """统一以 `drive_trash.get_drive_safe_trash_capability` 为唯一真相源派生 10 盘删除安全元数据。"""
    from app.services.drive_trash import get_drive_safe_trash_capability

    uniq_dts = list(dict.fromkeys(str(dt or "").strip().lower() for dt in drive_types if str(dt or "").strip()))
    perm_dts: list[str] = []
    soft_dts: list[str] = []
    sem_list: list[str] = []
    all_recycle = bool(uniq_dts)
    for dt in uniq_dts:
        can_safe, semantics, supports_move = get_drive_safe_trash_capability(dt)
        sem_list.append(semantics)
        if not can_safe:
            perm_dts.append(dt)
        if semantics == "permanent" and supports_move and can_safe:
            soft_dts.append(dt)
        if semantics != "recycle":
            all_recycle = False
    eff_sem = (
        sem_list[0]
        if len(sem_list) == 1
        else ("permanent" if perm_dts else ("soft_delete" if soft_dts else ("recycle" if uniq_dts else "local")))
    )
    return {
        "requires_permanent_confirm": bool(perm_dts),
        "permanent_drive_types": perm_dts,
        "will_soft_delete": bool(soft_dts),
        "soft_delete_drive_types": soft_dts,
        "delete_semantics": eff_sem,
        "supports_recycle": all_recycle,
    }


def summarize_recursive_delete_impact(
    db: Session,
    *,
    storage_kind: str = "cloud",
    account_id: int | None = None,
    items: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """统计待删条目包含的目录数、递归子文件数与总字节数（去重父子嵌套目录）。"""
    dir_items: list[str] = []
    file_items: list[dict[str, Any]] = []
    for it in items:
        p = str(it.get("path") or it.get("target_path") or "").strip()
        if not p:
            continue
        if bool(it.get("is_dir")):
            dir_items.append(norm_cloud_path(p) if storage_kind == "cloud" else p)
        else:
            file_items.append(it)

    if storage_kind == "local":
        from app.services._parts_b7_fix1.manifest import local_snapshot
        return local_snapshot(items)[0]

    top_dirs: list[str] = []
    for d in sorted(set(dir_items), key=lambda x: (len(x), x)):
        if d == "/":
            continue
        dcf = d.casefold()
        if not any(dcf == td.casefold() or dcf.startswith(td.casefold() + "/") for td in top_dirs):
            top_dirs.append(d)

    dir_sub_files, dir_sub_bytes = 0, 0
    if account_id and top_dirs:
        for d in top_dirs:
            cnt, total_sz = db.execute(
                select(func.count(DriveAccountLsdirCache.id), func.coalesce(func.sum(DriveAccountLsdirCache.size), 0)).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.is_dir.is_(False),
                    DriveAccountLsdirCache.full_path.like(f"{escape_like(d)}/%", escape="\\"),
                )
            ).one()
            dir_sub_files += int(cnt or 0)
            dir_sub_bytes += int(total_sz or 0)

    loose_paths = [
        norm_cloud_path(str(it.get("path") or it.get("target_path") or ""))
        for it in file_items
        if not any(
            norm_cloud_path(str(it.get("path") or it.get("target_path") or "")).casefold().startswith(td.casefold() + "/")
            for td in top_dirs
        )
    ]
    loose_bytes = 0
    if account_id and loose_paths:
        for i in range(0, len(loose_paths), 200):
            loose_bytes += int(
                db.execute(
                    select(func.coalesce(func.sum(DriveAccountLsdirCache.size), 0)).where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        DriveAccountLsdirCache.full_path.in_(loose_paths[i : i + 200]),
                    )
                ).scalar()
                or 0
            )
    return {
        "dir_count": len(dir_items),
        "recursive_file_count": len(loose_paths) + dir_sub_files,
        "recursive_total_bytes": loose_bytes + dir_sub_bytes,
        "has_non_empty_dir": dir_sub_files > 0,
    }


def preview_strm_impact(
    db: Session,
    *,
    storage_kind: str = "cloud",
    account_id: int | None = None,
    items: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """O(1) 预览云盘/本地删除将联动清理的本地 `.strm` 条目（零 rglob）。"""
    if not items:
        return {"ok": True, "strm_files": [], "strm_file_count": 0, "strm_rel_paths": []}
    if storage_kind == "cloud" and account_id:
        from app.services import core_client

        return core_client.preview_strm_hits_for_cloud_targets(
            db, account_id=int(account_id), items=[dict(it) for it in items]
        )
    hits = [
        str(it.get("path") or it.get("target_path") or "")
        for it in items
        if str(it.get("path") or it.get("target_path") or "").lower().endswith(".strm")
    ]
    return {"ok": True, "strm_files": hits[:50], "strm_file_count": len(hits), "strm_rel_paths": []}


def capture_organize_sources(db, aid, origin, expected):
    if not aid:
        return {}
    return snapshot_sources(db, aid, [{"path": origin}, {"path": expected}])


def retire_organize_sources(db, aid, item, result, original, conflict_policy):
    if result.status not in ("applied", "redundant"):
        return
    removed = []
    if item.origin_path and item.origin_path != result.dest_path:
        removed.append(dict(path=item.origin_path, fid=live_cache_fid(item.fid, item.origin_path, "")))
    if result.status == "applied" and (conflict_policy == "replace" or result.old_redundant_path):
        removed.append(dict(path=getattr(result, "old_dest_path", "") or result.dest_path,
                            fid=getattr(result, "replaced_old_fid", "")))
    metadata = retire_sources(db, aid, removed, original)
    batch = db.info.setdefault("organize_removed", {"removed_paths": [], "removed_sources": {}})
    batch["removed_paths"].extend(metadata["removed_paths"])
    batch["removed_sources"].update(metadata["removed_sources"])


def live_cache_fid(fid, path, drive_type):
    from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid
    value = str(fid or "")
    if value.startswith("olp:"):
        if not path or compact_lsdir_cache_fid(path, drive_type) != value:
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认缓存摘要对应的完整路径")
        return path
    if value.startswith("/") and path:
        return path
    return value


def snapshot_sources(db, account_id, items):
    """Snapshot identities before mutation, including descendants of selected directories."""
    from app.services._parts_b7_fix1.manifest import MAX_PREVIEW_PROOF_ITEMS, ProofLimitExceeded

    table = DriveAccountLsdirCache
    paths = {norm_cloud_path(i["path"]) for i in items if i.get("path")}
    parents = {norm_cloud_path(i["path"]).rstrip("/") + "/" for i in items if i.get("is_dir") and i.get("path")}
    parents.discard("/")
    match = table.full_path.in_(paths)
    for prefix in parents:
        match |= table.full_path.startswith(prefix, autoescape=True)
    query = select(table.full_path, table.fid, table.drive_type, table.updated_at_remote, table.is_dir).where(
        table.account_id == account_id, match)
    rows = db.execute(query.limit(MAX_PREVIEW_PROOF_ITEMS + 1) if parents else query).all()
    if parents and len(rows) > MAX_PREVIEW_PROOF_ITEMS:
        raise ProofLimitExceeded()
    return {r.full_path: (live_cache_fid(r.fid, r.full_path, r.drive_type),
                          r.updated_at_remote.isoformat() if r.updated_at_remote else "")
            if not r.is_dir else None for r in rows if r.fid and (
                r.full_path in paths or any(r.full_path.startswith(parent) for parent in parents))}


def retire_sources(db, account_id, items, snapshot, *, preserve_cache=False):
    from app.services import core_client
    from app.services.drama_progress_index import evict_drama_episode_progress_by_targets

    identities = {}
    unknown = []
    fids = []
    retired = {}
    selected = {norm_cloud_path(i["path"]) for i in items if i.get("path")}
    parents = {norm_cloud_path(i["path"]).rstrip("/") + "/" for i in items if i.get("is_dir") and i.get("path")}
    parents.discard("/")
    descendants = [dict(path=p, fid=v[0]) for p, v in snapshot.items()
                   if v and p not in selected and any(p.startswith(prefix) for prefix in parents)]
    for item in [*items, *descendants]:
        if item.get("fid"):
            fids.append(item["fid"])
        if not item.get("path"):
            continue
        path = norm_cloud_path(item["path"])
        old, version = snapshot.get(path) or ("", "")
        if old and not item.get("fid"):
            fids.append(old)
        fid = str(item.get("fid") or old).strip()
        retired[path] = "" if item.get("is_dir") or (path in snapshot and snapshot[path] is None and not item.get("fid")) else fid
        if not retired[path] or (path in snapshot and snapshot[path] is None):
            unknown.append(path)
            continue
        identity = {"source_fid": fid, "source_version": str(item.get("source_version") or (version if old == fid else ""))}
        if not identity["source_version"]:
            unknown.append(path)
            continue
        identities[path] = identity
        core_client.mark_media_replicas_orphaned(db, account_id=account_id, rel_paths=[path], **identity)
    paths = [*identities, *unknown]
    evict_drama_episode_progress_by_targets(db, account_id=account_id, fids=fids, paths=retired,
                                             preserve_cache=preserve_cache)
    return {"removed_paths": paths, "removed_sources": identities}


def execute_cloud_delete_and_sync(
    db: Session,
    *,
    account_id: int,
    items: Sequence[dict[str, Any]],
    mode: str,
    deleted_by: str,
    reason: str,
    allow_permanent_delete: bool = False,
    trigger_prefix: str = "file_manager",
) -> dict[str, Any]:
    """执行单账号云盘删除 + 仅按成功子集清缓存/标孤儿副本/0 秒 O(1) 删 STRM/通知 CAS 与刷新。"""
    from app.services import core_client, drive_trash
    from app.services.trash_verification import PartialTrashError
    from app.services.cache_freshness_coordinator import notify_mutation
    from app.services._parts_b7_fix1.links import apply_links, cloud_links
    from app.services.organize_records import invalidate_lsdir_cache_for_paths

    acc_row = db.get(DriveAccount, int(account_id))
    dt = str(getattr(acc_row, "drive_type", "") or "").strip().lower()
    safety = resolve_delete_safety_meta([dt] if dt else [])
    require_safe = bool(safety["requires_permanent_confirm"]) and (not bool(allow_permanent_delete))

    fids = [str(it.get("fid") or "").strip() for it in items if str(it.get("fid") or "").strip()]
    paths = [norm_cloud_path(str(it.get("path") or "")) for it in items if str(it.get("path") or "").strip()]
    errors: list[str] = []
    trashed_now = 0
    original = snapshot_sources(db, account_id, items)
    links = cloud_links(db, account_id, items, sources=original)
    from app.services.drama_writer_scope import admit_delete
    admit_delete(dict(writer_bind=db.get_bind(), account_id=account_id, account_name=acc_row.name), items, db)
    trash_res: dict[str, Any] = {}
    try:
        trash_res = drive_trash.trash_drive_files(
            db, account_id=int(account_id), fids=fids or None, paths=paths or None,
            dry_run=False, confirm=True, permanent=False, deleted_by=deleted_by, reason=reason,
            sync_strm_delete=False, require_safe_trash=require_safe, selected_items=items,
        ) or {}
        trashed_now = int(trash_res.get("trashed_count") or 0)
        if not bool(trash_res.get("ok", True)) or (paths and trashed_now == 0):
            raw_errs = trash_res.get("errors") or []
            err_hint = "; ".join(str(x) for x in raw_errs[:3]) if raw_errs else "云端未命中或移入回收站返回 0"
            errors.append(f"删除云盘项未成功(账号#{account_id})：{err_hint}")
    except ApiError as app_exc:
        if str(getattr(app_exc, "code", "") or "") in _HARD_PROPAGATE_CODES:
            raise
        if isinstance(app_exc, PartialTrashError):
            trash_res = {"targets": list(app_exc.confirmed)}
            trashed_now = len(app_exc.confirmed)
        errors.append(f"删除云盘项失败(账号#{account_id})：{app_exc}")
    except Exception as exc:
        errors.append(f"删除云盘项失败(账号#{account_id})：{exc}")

    raw_targets = trash_res.get("targets") if isinstance(trash_res, dict) else None
    succeeded_items: list[dict[str, Any]] = []
    if trashed_now > 0:
        if isinstance(raw_targets, list) and len(raw_targets) > trashed_now:
            errors.append("网盘返回的目标数超过成功数，无法核实删除子集")
        elif isinstance(raw_targets, list) and raw_targets:
            ok_fids = {str(t.get("fid") or "").strip() for t in raw_targets if isinstance(t, dict) and str(t.get("fid") or "").strip()}
            ok_paths = {norm_cloud_path(str(t.get("path") or "")) for t in raw_targets if isinstance(t, dict) and str(t.get("path") or "").strip()}
            succeeded_items = [
                dict(it)
                for it in items
                if (str(it.get("fid") or "").strip() in ok_fids)
                or (str(it.get("path") or "").strip() and norm_cloud_path(str(it.get("path") or "")) in ok_paths)
            ]
            if not succeeded_items:
                succeeded_items = [
                    {"path": norm_cloud_path(str(t.get("path") or "")), "is_dir": bool(t.get("is_dir")), "fid": str(t.get("fid") or "")}
                    for t in raw_targets
                    if isinstance(t, dict) and str(t.get("path") or "").strip()
                ]
        elif trashed_now >= len(items):
            succeeded_items = [dict(it) for it in items]

    succeeded_paths = [norm_cloud_path(str(it.get("path") or "")) for it in succeeded_items if str(it.get("path") or "").strip()]
    cache_evicted, deleted_strm, removed_sidecars = 0, 0, 0
    removed_dirs: list[str] = []
    instant_strm_applied, instant_needs_full_rebuild, media_refresh_triggered = False, False, False

    mutation = retire_sources(db, account_id, succeeded_items, original, preserve_cache=bool(succeeded_paths))
    if succeeded_paths:
        cache_evicted += invalidate_lsdir_cache_for_paths(db, account_id=int(account_id), paths=succeeded_paths)
    if succeeded_paths and acc_row is not None:
        inc_res = apply_links(db, acc_row, succeeded_items, links)
        errors.extend(inc_res["errors"])
        instant_strm_applied = bool(inc_res.get("applied"))
        instant_needs_full_rebuild = bool(inc_res.get("needs_full_rebuild"))
        deleted_strm += int(inc_res.get("removed") or 0)
        removed_sidecars += int(inc_res.get("removed_sidecars") or 0)
        removed_dirs.extend(list(inc_res.get("removed_dirs") or []))
        media_refresh_triggered = bool(inc_res.get("media_refresh_triggered"))
        notify_mutation(
            acc_row,
            [p.rsplit("/", 1)[0] or "/" for p in succeeded_paths],
            write_through_done=bool(trashed_now > 0 and not errors),
            invalidate_adapter_cache=True,
            source=f"{trigger_prefix}:delete_{mode}",
        )
        _cas_del_paths = list(succeeded_paths)
        core_client.run_after_commit(
            db,
            lambda aid=int(account_id), paths_copy=_cas_del_paths: core_client.notify_cas_source_lifecycle_change(
                event="delete", account_id=aid, rel_paths=paths_copy
            ),
        )
    return {
        "trashed_count": trashed_now, "succeeded_paths": succeeded_paths,
        "deleted_fids": [it["fid"] for it in succeeded_items if it.get("fid")],
        "mutation": mutation,
        "cache_evicted": cache_evicted,
        "deleted_strm": deleted_strm,
        "removed_sidecars": removed_sidecars,
        "removed_dirs": removed_dirs,
        "instant_strm_applied": instant_strm_applied,
        "instant_needs_full_rebuild": instant_needs_full_rebuild,
        "media_refresh_triggered": media_refresh_triggered,
        "errors": errors,
    }


def _load_account_and_lazy_adapter(db: Session, account_id: int) -> tuple[DriveAccount, Any]:
    """Phase 1 纯 DB 装配账号与适配器（不触发 adapter.init() 外网认证）；若单测已打桩则原样透传。"""
    from app.core.errors import not_found
    from app.services import drive_trash

    loader = drive_trash._load_account_and_adapter
    if not (
        getattr(loader, "__module__", "") == "app.services.drive_trash"
        and getattr(loader, "__qualname__", "") == "_load_account_and_adapter"
    ):
        return loader(db, int(account_id))
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    if not bool(account.enabled):
        raise bad_request("DRIVE_ACCOUNT_DISABLED", f"账号「{account.name}」已停用")
    cfg = drive_trash.AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    adapter = drive_trash.AdapterFactory.create_adapter(
        account.drive_type,
        cookie=account.cookie or "",
        config=cfg,
        account_name=str(account.name or ""),
        generation=(account.id, account.credential_epoch),
    )
    if adapter is None:
        raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", f"不支持的网盘类型：{account.drive_type}")
    return account, adapter


def prepare_cloud_delete_account(
    db: Session,
    *,
    account_id: int,
    items: Sequence[dict[str, Any]],
    allow_permanent_delete: bool,
) -> dict[str, Any]:
    """Phase 1 纯 DB 读取：装配账号、适配器、安全矩阵、缓存快照与受保护根，不含任何网盘 I/O。"""
    from app.services import drive_trash
    from app.services.lsdir_engine.profiles import get_drive_scan_profile

    from app.services._parts_b7_fix1.links import cloud_links
    account, adapter = _load_account_and_lazy_adapter(db, int(account_id))
    acc_id = int(account.id)
    acc_name = str(account.name or "")
    acc_dt = str(account.drive_type or "").strip().lower()
    semantics = drive_trash.get_adapter_delete_semantics(adapter, acc_dt)
    soft_avail = drive_trash._is_soft_delete_enabled(adapter, semantics)
    use_soft_delete = bool(soft_avail and semantics == "permanent")
    if not allow_permanent_delete and not use_soft_delete and semantics in ("permanent", "unknown"):
        raise bad_request(
            "DRIVE_TRASH_UNSUPPORTED",
            f"当前网盘（{acc_dt}）开放接口无回收站且不支持软删除，需显式开启 allow_permanent_delete 确认不可恢复的删除操作",
        )
    keep_days = drive_trash.get_soft_delete_keep_days(account)
    raw_paths = [drive_trash._validate_trash_path(it["path"]) for it in items if it.get("path")]
    raw_fids = [str(it["fid"]).strip() for it in items if it.get("fid")]
    from app.services.organize_records_query import _to_utc_iso
    original = snapshot_sources(db, acc_id, items)
    cache_by_path: dict[str, dict[str, Any]] = {}
    if raw_paths:
        for r in db.scalars(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.full_path.in_(raw_paths),
            )
        ).all():
            cache_by_path[str(r.full_path)] = {
                "parent_fid": r.parent_fid,
                "expected_size": r.size, "expected_modified": r.updated_at_remote, "display_modified": _to_utc_iso(r.updated_at_remote),
                "fid": live_cache_fid(r.fid, r.full_path, acc_dt), "name": str(r.name or ""), "is_dir": bool(r.is_dir), "size": int(r.size or 0),
            }
    cache_by_fid: dict[str, dict[str, Any]] = {}
    if raw_fids:
        for r in db.scalars(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.fid.in_(raw_fids),
            )
        ).all():
            if not r.is_dir and not raw_paths:
                original[r.full_path] = (live_cache_fid(r.fid, r.full_path, acc_dt), r.updated_at_remote.isoformat() if r.updated_at_remote else "")
            cache_by_fid[str(r.fid)] = {
                "path": str(r.full_path or ""), "parent_fid": r.parent_fid,
                "name": str(r.name or ""), "is_dir": bool(r.is_dir), "size": int(r.size or 0),
            }
    return {
        "account_id": acc_id, "account_name": acc_name, "drive_type": acc_dt,
        "adapter": adapter, "semantics": semantics, "use_soft_delete": use_soft_delete, "keep_days": keep_days,
        "items": [dict(it) for it in items], "links": cloud_links(db, acc_id, items, sources=original),
        "permanent": semantics in ("permanent", "unknown") and not use_soft_delete and allow_permanent_delete,
        "cache_by_path": cache_by_path,
        "original_sources": original, "writer_bind": db.get_bind(),
        "cache_by_fid": cache_by_fid,
        "protected_roots": collect_protected_roots(db, storage_kind="cloud", account_id=acc_id),
        "root_fid": str(get_drive_scan_profile(acc_dt).root_fid or "0"),
    }


def _check_detached_protected_targets(ctx: dict[str, Any], targets: list[dict[str, Any]]) -> None:
    prot_pairs = [(norm_cloud_path(r["path"]), r["reason"]) for r in ctx["protected_roots"]]
    adapter = ctx["adapter"]
    unresolved_fids: list[str] = []
    for t in targets:
        p = str(t.get("path") or "").strip()
        if not p and str(t.get("fid") or "").strip() and hasattr(adapter, "resolve_path_by_fid"):
            try:
                rev = str(adapter.resolve_path_by_fid(str(t["fid"])) or "").strip()
                if rev:
                    p = norm_cloud_path(rev)
                    t["path"] = p
            except Exception as exc:
                logger.debug("detached resolve_path_by_fid failed fid=%s err=%s", t.get("fid"), exc)
        if not p:
            unresolved_fids.append(str(t.get("fid") or ""))
            continue
        del_p = norm_cloud_path(p)
        if del_p == "/":
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "安全限制：禁止删除网盘根目录")
        del_cf = del_p.casefold()
        for prot_p, reason in prot_pairs:
            if prot_p != "/" and (del_cf == prot_p.casefold() or prot_p.casefold().startswith(del_cf + "/")):
                raise bad_request("DRIVE_TRASH_PROTECTED_PATH", f"安全限制：禁止删除受保护目录或其上级目录 {del_p}（{prot_p} · {reason}）")
    if unresolved_fids and prot_pairs:
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", f"安全限制：无法反解待删 fid 路径（{unresolved_fids[0]}），已保守拦截")


def run_cloud_delete_detached(ctx: dict[str, Any], *, deleted_by: str, reason: str) -> dict[str, Any]:
    """Phase 1.5 零 DB 连接执行云盘删除（adapter.get_fids / move_files / rename / delete 期间 active_conns == 0）。"""
    from datetime import timedelta
    from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text
    from app.db.session import SessionLocal
    from app.models.soft_delete_item import SoftDeleteItem
    from app.services import drive_trash
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    adapter = ctx["adapter"]
    acc_id, acc_name, acc_dt = ctx["account_id"], ctx["account_name"], ctx["drive_type"]
    if not getattr(adapter, "is_active", False):
        init_fn = getattr(adapter, "init", None)
        if callable(init_fn):
            try:
                if init_fn() is False:
                    raise RuntimeError(getattr(adapter, "last_init_error", None) or "账号认证初始化失败")
            except Exception as exc:
                raise bad_request("DRIVE_ACCOUNT_INIT_FAILED", f"网盘账号初始化失败：{scrub_sensitive_text(humanize_adapter_error(exc))}")
    from app.services._parts_b7_fix1.cloud import selected_targets
    targets = selected_targets(ctx)
    _check_detached_protected_targets(ctx, targets)
    if len(targets) > drive_trash.MAX_TRASH_BATCH:
        raise bad_request("DRIVE_TRASH_LIMIT_EXCEEDED", f"单次最多允许删除 {drive_trash.MAX_TRASH_BATCH} 项（当前 {len(targets)} 项）")
    if not targets:
        return {"trashed_count": 0, "succeeded_items": [], "errors": [f"删除云盘项未成功(账号#{acc_id})：未解析到可删除目标"], "targets": [], "soft_deleted": False}

    errors: list[str] = []
    succeeded_targets: list[dict[str, Any]] = []
    with acquire_account_write(normalize_account_key(acc_name), paths=drive_trash._lock_paths_from_targets(targets, include_soft_root=ctx["use_soft_delete"]), owner="drive_trash", wait_seconds=15.0):
        from app.services import trash_verification as verify
        from app.services.drama_writer_scope import admit_delete, validate_remote_write
        if not ctx["use_soft_delete"] and not hasattr(adapter, "delete"):
            raise bad_request("DRIVE_TRASH_UNSUPPORTED", f"当前网盘类型（{acc_dt}）暂不支持删除接口")
        verify.verify_targets(adapter, targets, permanent=ctx.get("permanent", False))
        if ctx.get("records"):
            from app.services._parts_b7_fix1.manifest import recheck_records
            recheck_records(ctx["writer_bind"], ctx["records"])
        admit_delete(ctx, targets)
        if ctx["use_soft_delete"]:
            now_utc = drive_trash._utcnow()
            purge_after = now_utc + timedelta(days=int(ctx["keep_days"]))
            dir_cache: dict[str, str] = {}
            try:
                for t in targets:
                    src_path = norm_cloud_path(t.get("path") or f"/{t['name']}")
                    p_dir = posixpath.dirname(src_path)
                    p_leaf = posixpath.basename(p_dir.rstrip("/")) if p_dir and p_dir != "/" else ""
                    dst_dir = f"{drive_trash.SOFT_DELETE_ROOT}/{now_utc:%Y-%m-%d}/{p_leaf}".rstrip("/")
                    validate_remote_write(ctx.get("pending_writers"))
                    dst_dir_fid = drive_trash._ensure_remote_dir_fid(adapter, dst_dir, dir_cache)
                    existing_names = drive_trash._list_dir_names(adapter, dst_dir_fid)
                    orig_name = str(t.get("name") or posixpath.basename(src_path) or t["fid"])
                    final_name = drive_trash._dedup_name(orig_name, t["fid"], existing_names, is_dir=bool(t.get("is_dir")))
                    validate_remote_write(ctx.get("pending_writers"))
                    moved_fid = verify.move_to_trash(adapter, t, final_name, dst_dir, dst_dir_fid)
                    with SessionLocal() as sdb:
                        sdb.add(SoftDeleteItem(account_id=acc_id, account_name=acc_name[:128], drive_type=acc_dt[:32], src_path=src_path[:512], dst_path=f"{dst_dir}/{final_name}"[:512], fid=moved_fid, size=int(t.get("size") or 0), is_dir=bool(t.get("is_dir")), deleted_at=now_utc, deleted_by=str(deleted_by or "manual")[:128], reason=str(reason or "")[:255] or None, purge_after=purge_after))
                        sdb.commit()
                    succeeded_targets.append(t)
            except Exception as exc:
                errors.append(f"删除云盘项失败(账号#{acc_id})：{scrub_sensitive_text(humanize_adapter_error(exc))}")
        else:
            try:
                validate_remote_write(ctx.get("pending_writers"))
                resp = verify.delete_verified(adapter, targets, permanent=ctx.get("permanent", False))
                if not verify.accepted(resp):
                    msg = str((resp or {}).get("message") or (resp or {}).get("msg") or f"code={(resp or {}).get('code')}") if isinstance(resp, dict) else "返回 False"
                    errors.append(f"删除云盘项未成功(账号#{acc_id})：{scrub_sensitive_text(msg)}")
                else:
                    succeeded_targets = list(targets)
            except verify.PartialTrashError as exc:
                succeeded_targets = list(exc.confirmed)
                errors.append(str(exc))
            except Exception as exc:
                errors.append(f"删除云盘项失败(账号#{acc_id})：{scrub_sensitive_text(humanize_adapter_error(exc))}")

    return {
        "trashed_count": len(succeeded_targets), "deleted_fids": [t["fid"] for t in succeeded_targets],
        "succeeded_items": succeeded_targets, "errors": errors, "targets": targets,
        "soft_deleted": bool(ctx["use_soft_delete"]),
    }


def finalize_cloud_delete_db(
    db: Session,
    *,
    ctx: dict[str, Any],
    io_res: dict[str, Any],
    mode: str,
    trigger_prefix: str,
) -> dict[str, Any]:
    """Phase 2 短写：清缓存、标孤儿副本、O(1) 删 STRM。"""
    from types import SimpleNamespace
    from app.services import organize_records
    from app.services._parts_b7_fix1.links import apply_links

    from app.services.drama_writer_scope import finish_with_transaction
    if writers := ctx.pop("pending_writers", None):
        finish_with_transaction(db, writers)
    acc_id = int(ctx["account_id"])
    acc_row = db.get(DriveAccount, acc_id)
    succeeded_items = list(io_res["succeeded_items"])
    succeeded_paths = [norm_cloud_path(str(it.get("path") or "")) for it in succeeded_items if str(it.get("path") or "").strip()]
    cache_evicted, deleted_strm, removed_sidecars = 0, 0, 0
    removed_dirs: list[str] = []
    instant_applied, instant_rebuild, media_refreshed = False, False, False
    succeeded_fids = [str(it.get("fid") or "").strip() for it in succeeded_items if str(it.get("fid") or "").strip()]
    extra_cascade_items: list[dict[str, Any]] = []
    mutation = retire_sources(db, acc_id, succeeded_items, ctx.get("original_sources", {}), preserve_cache=True)
    if succeeded_paths or succeeded_fids:
        extra_cascade_items = organize_records.collect_lsdir_cache_cascade_items(
            db, account_id=acc_id, paths=succeeded_paths, fids=succeeded_fids,
        )
        extras = [i for i in extra_cascade_items if i.get("path") not in mutation["removed_paths"]]
        if extras:
            retire_sources(db, acc_id, extras, ctx.get("original_sources", {}), preserve_cache=True)
        cache_evicted += organize_records.invalidate_lsdir_cache_for_paths(
            db, account_id=acc_id, paths=succeeded_paths, fids=succeeded_fids,
        )
    if (succeeded_paths or extra_cascade_items) and acc_row is not None:
        inc_res = apply_links(db, acc_row, succeeded_items, ctx.get("links", []))
        io_res["errors"].extend(inc_res["errors"])
        instant_applied = bool(inc_res.get("applied"))
        instant_rebuild = bool(inc_res.get("needs_full_rebuild"))
        deleted_strm += int(inc_res.get("removed") or 0)
        removed_sidecars += int(inc_res.get("removed_sidecars") or 0)
        removed_dirs.extend(list(inc_res.get("removed_dirs") or []))
        media_refreshed = bool(inc_res.get("media_refresh_triggered"))
    return {
        "trashed_count": int(io_res["trashed_count"]),
        "cache_evicted": cache_evicted,
        "deleted_strm": deleted_strm,
        "removed_sidecars": removed_sidecars,
        "removed_dirs": removed_dirs,
        "instant_strm_applied": instant_applied,
        "instant_needs_full_rebuild": instant_rebuild,
        "media_refresh_triggered": media_refreshed,
        "errors": list(io_res["errors"]),
        "succeeded_paths": succeeded_paths, "deleted_fids": succeeded_fids,
        "mutation": mutation,
        "acc_snap": SimpleNamespace(id=acc_id, name=ctx["account_name"], drive_type=ctx["drive_type"]),
    }
