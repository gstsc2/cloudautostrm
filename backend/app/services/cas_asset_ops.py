"""WP-3B: CAS 资产孤儿清理、单条主动删除与按目标备盘一键移除运维操作模块。

边界声明：
- 本模块严禁导入受保护 Core 模块（`dl2_redirect` / `native_cas` 等），由 `native_cas.py` 注入锁、缓存驱逐与路径解析回调；
- 绝不触碰主盘原视频文件；远端 `/cas/` 副本删除严格校验落于受管 `cas_root_dir` 内、仅按 `fids` 删除（`paths=None`），
  并自动阻断迅雷/光鸭等无安全回收站网盘的物理强删。
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import posixpath
import re
import threading
from weakref import WeakSet
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from sqlalchemy import select

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_replica import MediaReplica, compute_origin_path_hash, normalize_replica_rel_path
from app.services.dl302_settings import get_dl302_setting_readonly, load_dl302_config
from app.services.lsdir_engine import cache_versions

logger = logging.getLogger(__name__)

_BLOCKED_REMOTE_DELETE_DRIVES: frozenset[str] = frozenset({"xunlei", "guangya"})

# Order: one manifest path, then the reference gate. Registrations can run in
# parallel. Deletion never waits for a writer while holding a path or a DB row.
_REFERENCE_GATE = threading.RLock()
_MUTATIONS = defaultdict(int)
_PENDING_REGISTRATIONS = WeakSet()


@contextmanager
def cas_reference_mutation():
    owner = threading.get_ident()
    with _REFERENCE_GATE:
        _MUTATIONS[owner] += 1
    try:
        yield
    finally:
        with _REFERENCE_GATE:
            _MUTATIONS[owner] -= 1
            if not _MUTATIONS[owner]:
                del _MUTATIONS[owner]


def track_replica_registration(db):
    """A caller-owned session can commit the flushed row after upsert returns."""
    transaction = db.get_transaction()
    if transaction is not None:
        with _REFERENCE_GATE:
            _PENDING_REGISTRATIONS.add(transaction)


def _other_registrations_pending():
    return (any(owner != threading.get_ident() for owner in _MUTATIONS)
            or any(tx.session.get_transaction() is tx for tx in _PENDING_REGISTRATIONS))


def _configured_root(db):
    cfg = load_dl302_config(get_dl302_setting_readonly(db))
    return str(cfg.get("cas_root_dir") or "/cas").strip() or "/cas"


def _is_remote_path_within_cas_root(remote_path: str, cas_root_dir: str) -> bool:
    raw = str(remote_path or "").strip().replace("\\", "/")
    root = str(cas_root_dir or "/cas").strip().replace("\\", "/")
    if not raw or not root:
        return False
    raw_parts = [seg for seg in raw.split("/") if seg]
    root_parts = [seg for seg in root.split("/") if seg]
    if not root_parts or any(seg in (".", "..") for seg in raw_parts) or any(seg in (".", "..") for seg in root_parts):
        return False
    if len(raw_parts) <= len(root_parts):
        return False
    return [s.casefold() for s in raw_parts[: len(root_parts)]] == [s.casefold() for s in root_parts]


def is_legacy_casx(data: dict) -> bool:
    if data.get("legacy_casx_source") or data.get("legacy_casx_converted") or data.get("format") == "legacy_casx_converted":
        return True
    return any(s.get("legacy_casx_converted") or s.get("role") == "legacy_casx_converted"
               or "_legacy_casx" in normalize_replica_rel_path(gc_source_path(s)).lower().split("/")
               for s in data.get("sources") or [] if isinstance(s, dict))


def _has_valid_origin_source(sources: list[dict[str, Any]]) -> bool:
    return any(not _is_replica_source(s) for s in sources if isinstance(s, dict))


def evict_cas_dataplane(account_ids, rel_path=""):
    from app.services import playback_sync

    for aid in set(account_ids):
        if aid > 0:
            try:
                playback_sync.evict_storage_account(account_id=aid)
            except Exception as exc:
                logger.warning("CAS dataplane eviction failed: %s", type(exc).__name__)
    if rel_path:
        playback_sync.evict_playback_path_cache(drive_key="cas", clean_path=rel_path)


def _is_replica_source(src: dict[str, Any]) -> bool:
    return str(src.get("role") or "").strip().lower() == "rapid_replica" or bool(src.get("rapid_uploaded"))


def resolve_safe_cas_target(store_root: Path, rel_path: str | Path) -> Path | None:
    """M-1: 在 resolve() 前逐级校验 store_root 下每个中间目录与叶节点非软链，防根内软链越界删改真实 .cas。"""
    clean_rel = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel:
        return None
    parts = PurePosixPath(clean_rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts) or not clean_rel.lower().endswith(".cas"):
        return None
    try:
        root_real = store_root.resolve()
        cur = store_root
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                return None
        resolved = cur.resolve()
        if not resolved.is_relative_to(root_real) or resolved.suffix.lower() != ".cas":
            return None
        return resolved
    except OSError as exc:
        logger.debug("resolve_safe_cas_target skipped path=%s err=%s", clean_rel, exc)
        return None


def read_cas_excluded_account_ids(cas_path: Path) -> set[int]:
    """读取本地 .cas 清单的 excluded_account_ids（仅用于自动化/全量任务跳过用户已移除备盘）。"""
    if not cas_path.is_file() or cas_path.is_symlink():
        return set()
    try:
        data = json.loads(cas_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {int(x) for x in (data.get("excluded_account_ids") or []) if x is not None and int(x) > 0}
    except Exception as exc:
        logger.debug("read_cas_excluded_account_ids skipped path=%s err=%s", cas_path, exc)
    return set()


def merge_cas_excluded_account_ids(
    existing_data: dict[str, Any] | None,
    new_sources: list[dict[str, Any]],
    *,
    explicit_target_account_ids: set[int] | None = None,
) -> list[int]:
    """合并保留 excluded_account_ids；仅当人工显式指定目标账号且重传成功写入 sources 时才移出排除集。"""
    if not isinstance(existing_data, dict):
        return []
    excluded = {int(x) for x in (existing_data.get("excluded_account_ids") or []) if x is not None and int(x) > 0}
    if excluded and explicit_target_account_ids:
        succeeded_aids = {
            int(s.get("account_id") or 0)
            for s in new_sources
            if isinstance(s, dict) and _is_replica_source(s) and int(s.get("account_id") or 0) > 0
        }
        excluded -= (explicit_target_account_ids & succeeded_aids)
    return sorted(excluded)


def evaluate_remote_replica_for_delete(
    rep: MediaReplica,
    *,
    eff_cas_root: str,
    acc_enabled_map: dict[int, bool],
    reason: str,
    enforce_cas_root_block: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """统一校验远端 CAS 副本删盘安全性（cas_root_dir 边界 + 阻断迅雷/光鸭物理强删 + 绝不触碰主盘原片）。"""
    from app.services import drive_trash

    rep_path = str(rep.replica_path or "").strip()
    rep_dtype = str(rep.replica_drive_type or "").strip().lower()
    if not _is_remote_path_within_cas_root(rep_path, eff_cas_root):
        if enforce_cas_root_block:
            return None, {
                "replica_id": int(rep.id),
                "account_id": int(rep.replica_account_id),
                "drive_type": rep_dtype,
                "replica_path": rep_path,
                "reason": f"安全拦截：副本路径超出受管 cas_root_dir（{eff_cas_root}）范围",
            }
        return None, None
    orig_norm = "/" + normalize_replica_rel_path(rep.origin_rel_path).strip("/")
    rep_norm = "/" + normalize_replica_rel_path(rep_path)
    if int(rep.replica_account_id) == int(rep.origin_account_id) and rep_norm.casefold() == orig_norm.casefold():
        return None, {
            "replica_id": int(rep.id),
            "account_id": int(rep.replica_account_id),
            "drive_type": rep_dtype,
            "replica_path": rep_path,
            "reason": "安全拦截：禁止删除主盘原视频文件",
        }
    can_safe, semantics, _supports_move = drive_trash.get_drive_safe_trash_capability(rep_dtype)
    if rep_dtype in _BLOCKED_REMOTE_DELETE_DRIVES or not can_safe:
        return None, {
            "replica_id": int(rep.id),
            "account_id": int(rep.replica_account_id),
            "drive_type": rep_dtype,
            "replica_path": rep_path,
            "reason": f"安全拦截：{rep_dtype}（delete_semantics={semantics}）禁止物理强删",
        }
    rep_fid_clean = str(rep.replica_fid or "").strip()
    if not rep_fid_clean:
        return None, None
    fsize = max(0, int(rep.file_size or 0))
    return {
        "replica_id": int(rep.id),
        "origin_account_id": int(rep.origin_account_id),
        "origin_rel_path": str(rep.origin_rel_path or ""),
        "replica_account_id": int(rep.replica_account_id),
        "replica_account_enabled": bool(acc_enabled_map.get(int(rep.replica_account_id), False)),
        "replica_drive_type": rep_dtype,
        "replica_fid": rep_fid_clean,
        "replica_path": rep_path,
        "file_size": fsize,
        "state": str(rep.state),
        "reason": reason,
    }, None


def _public_candidate(snap: dict[str, Any]) -> dict[str, Any]:
    return {k: snap[k] for k in ("replica_id", "origin_account_id", "replica_account_id", "replica_drive_type",
                                  "replica_fid", "replica_path", "file_size", "state", "reason")}


def mark_replica_ids_deleted(db: Any | None, replica_ids: list[int], *, session_bind: Any = None,
                             backup_account: int | None = None, expected_fid: str | None = None) -> int:
    if not replica_ids:
        return 0
    from app.db.session import session_scope

    now_utc = datetime.now(timezone.utc)

    def _do(wdb: Any) -> int:
        stmt = select(MediaReplica).where(MediaReplica.id.in_(replica_ids), *_backup_filters())
        if backup_account is not None:
            stmt = stmt.where(MediaReplica.replica_account_id == backup_account).with_for_update()
            if expected_fid is not None:
                stmt = stmt.where(MediaReplica.replica_fid == expected_fid)
            stmt = stmt.execution_options(populate_existing=True)
        rows = wdb.execute(stmt).scalars().all()
        cnt = 0
        for r in rows:
            if expected_fid is not None and r.replica_fid != expected_fid:
                continue
            if str(r.state or "") != "deleted":
                r.state = "deleted"
                r.updated_at = now_utc
                cnt += 1
        return cnt

    if db is not None:
        cnt = _do(db)
        db.commit()
        return cnt
    with session_scope(bind=session_bind, auto_commit=True) as wdb:
        return _do(wdb)


def execute_safe_remote_cas_deletes(
    db: Any | None,
    deletable_snaps: list[dict[str, Any]],
    *,
    trigger: str,
    reason: str,
    eff_cas_root: str,
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any] | None,
    on_remote_deleted: Callable[[dict[str, Any]], None] | None = None,
    revalidate: Callable[[dict[str, Any]], bool] | None = None,
    orphan_check: Callable[[Any], bool] | None = None,
    session_bind: Any = None,
) -> tuple[int, int, list[str], set[int]]:
    """逐条独立检查活跃引用计数 -> 独立短会话仅按 fids 移入回收站（paths=None）-> 标记 MediaReplica deleted。"""
    from app.db.session import session_scope
    from app.services import drive_trash

    remote_deleted = remote_reclaimed_bytes = 0
    remote_errors: list[str] = []
    marked_ids: set[int] = set()
    guarded = trigger in ("cas_remove_backup_account", "cas_asset_delete", "cas_orphan_cleanup")

    def _blocked_by_ledger(snap: dict[str, Any]) -> bool:
        rep_id, rep_acc_id, rep_fid = snap["replica_id"], snap["replica_account_id"], snap["replica_fid"]

        def _q(sess: Any) -> bool:
            if guarded and sess.scalar(select(MediaReplica.id).where(
                *_backup_filters(rep_acc_id), MediaReplica.id == rep_id,
                MediaReplica.replica_fid == rep_fid, MediaReplica.replica_path == snap["replica_path"],
                MediaReplica.replica_drive_type == snap["replica_drive_type"],
                DriveAccount.id == rep_acc_id, DriveAccount.enabled.is_(True),
                DriveAccount.drive_type == MediaReplica.replica_drive_type,
            )) is None:
                return True
            shared = MediaReplica.replica_fid == rep_fid
            if trigger == "cas_orphan_cleanup":
                shared |= MediaReplica.replica_path == snap["replica_path"]
            return sess.scalar(select(MediaReplica.id).where(
                MediaReplica.replica_account_id == rep_acc_id, shared,
                MediaReplica.state != "deleted" if guarded else MediaReplica.state == "active",
                MediaReplica.id != rep_id,
            ).limit(1)) is not None

        if db is not None:
            return _q(db)
        with session_scope(bind=session_bind, auto_commit=False) as cdb:
            return _q(cdb)

    for snap in deletable_snaps:
        rep_id, rep_acc_id = int(snap["replica_id"]), int(snap["replica_account_id"])
        rep_fid, rep_path = str(snap["replica_fid"]), str(snap["replica_path"])
        rep_size = int(snap["file_size"] or 0)
        if not bool(snap["replica_account_enabled"]):
            remote_errors.append(f"replica_id={rep_id}: 目标账号不可用")
            continue
        try:
            adapter = _verified_gc_adapter(snap, eff_cas_root, session_bind) if revalidate else None
            if revalidate and not revalidate(snap):
                remote_errors.append(f"replica_id={rep_id}: 副本状态已变化，跳过本次回收")
                continue
            call_kw = dict(
                account_id=rep_acc_id,
                fids=[rep_fid],
                paths=None,
                path_hints={rep_fid: rep_path},
                dry_run=False,
                confirm=True,
                require_safe_trash=True,
                sync_strm_delete=False,
                trigger=trigger,
                reason=reason,
            )
            if adapter is not None:
                call_kw["adapter_override"] = adapter
            orphan = trigger == "cas_orphan_cleanup"
            with _REFERENCE_GATE if orphan else nullcontext():
                if orphan and (_other_registrations_pending() or not orphan_check):
                    continue
                if _blocked_by_ledger(snap):
                    if revalidate or guarded:
                        remote_errors.append(f"replica_id={rep_id}: 副本已变化或存在其他引用")
                        continue
                    mark_replica_ids_deleted(db, [rep_id], session_bind=session_bind)
                    marked_ids.add(rep_id)
                    remote_deleted += 1
                    continue
                trash_session = nullcontext(db) if db is not None else session_scope(bind=session_bind, auto_commit=False)
                with trash_session as tdb:
                    if orphan and not orphan_check(tdb):
                        continue
                    trash_res = drive_trash.trash_drive_files(tdb, **call_kw)
            if (not isinstance(trash_res, dict) or not trash_res.get("ok")
                    or (guarded and (trash_res["ok"] is not True or type(trash_res.get("trashed_count")) is not int
                                     or trash_res["trashed_count"] != 1))
                    or (revalidate and trash_res.get("trashed_count", 1) != 1)):
                remote_errors.append(scrub_err(f"replica_id={rep_id}: {trash_res}", max_len=240))
                continue
            remote_deleted += 1
            remote_reclaimed_bytes += rep_size
            try:
                if rep_id:
                    if revalidate:
                        _finish_gc_claim(snap, session_bind)
                    elif guarded:
                        if not mark_replica_ids_deleted(db, [rep_id], session_bind=session_bind,
                                                        backup_account=rep_acc_id, expected_fid=rep_fid):
                            remote_errors.append(f"replica_id={rep_id}: 台账已变化，保留新记录")
                            continue
                    else:
                        mark_replica_ids_deleted(db, [rep_id], session_bind=session_bind)
                    marked_ids.add(rep_id)
                if evict_account_path:
                    evict_account_path(rep_acc_id, rep_path)
            finally:
                if on_remote_deleted is not None:
                    on_remote_deleted(snap)
        except Exception as exc:
            safe_exc = scrub_err(exc, max_len=200)
            logger.warning("delete remote cas replica failed id=%s path=%s err=%s", rep_id, rep_path, safe_exc)
            remote_errors.append(f"replica_id={rep_id}: {safe_exc}")
    return remote_deleted, remote_reclaimed_bytes, remote_errors, marked_ids


def _reference_path(remote):
    return posixpath.normpath("/" + normalize_replica_rel_path(remote)).casefold()


def _orphan_manifest_index(store):
    """Account-less sources can bind at playback. An incomplete scan proves nothing."""
    refs, legacy_rels = defaultdict(set), set()

    def failed(exc):
        raise exc

    if store.is_symlink():
        return {}, set()
    try:
        for parent, dirs, files in os.walk(store, onerror=failed):
            if any((Path(parent) / d).is_symlink() for d in dirs):
                return {}, set()
            for filename in files:
                if not filename.lower().endswith(".cas"):
                    continue
                rel = (Path(parent) / filename).relative_to(store)
                path = resolve_safe_cas_target(store, rel)
                data = read_gc_manifest(path) if path else {}
                if not data or not all(isinstance(s, dict) for s in data["sources"]):
                    return {}, set()
                if is_legacy_casx(data):
                    legacy_rels.add(normalize_replica_rel_path(data.get("rel_path") or path.name[:-4]))
                for i, src in enumerate(data["sources"]):
                    aid = gc_int(src.get("account_id"))
                    for key in ("fid", "file_id"):
                        if fid := str(src.get(key) or "").strip():
                            refs[aid, "fid", fid].add((path, i))
                    fallback = data.get("rel_path") if not gc_source_path(src) else ""
                    for remote in (src.get("path"), src.get("remote_path"), fallback):
                        if remote:
                            refs[aid, "path", _reference_path(remote)].add((path, i))
    except OSError as exc:
        logger.warning("CAS reference scan incomplete: %s", type(exc).__name__)
        return {}, set()
    return refs, legacy_rels


def _sole_orphan_manifest(index, aid, fid, remote, origin):
    refs, legacy_rels = index
    if normalize_replica_rel_path(origin) in legacy_rels:
        return None
    matches = set()
    for account in (aid, 0):
        matches.update(refs.get((account, "fid", fid), ()))
        matches.update(refs.get((account, "path", _reference_path(remote)), ()))
    return next(iter(matches))[0] if len(matches) == 1 else None


def _manifest_identity_matches(store, path, data, root):
    rel = normalize_replica_rel_path(data.get("rel_path"))
    if not rel or any(p in (".", "..") for p in rel.split("/")):
        return False
    name = str(data.get("name") or "")
    if name and (name[:-4] if name.lower().endswith(".cas") else name) != path.stem:
        return False
    actual = path.relative_to(store.resolve()).as_posix()[:-4]
    return actual == rel or any(actual == f"{prefix}/{rel}" for prefix in (root.strip("/"), "cas", "CAS"))


def _healthy_lsdir(db, aid):
    from app.services import drive_account_lsdir_refresh_status

    cache = DriveAccountLsdirCache
    if not db.scalar(select(cache.id).where(cache.account_id == aid).limit(1)):
        return False
    status = drive_account_lsdir_refresh_status.get_status(aid, refresh_from_disk=True)
    code = str(status.get("status") or "").strip().lower()
    error = str(status.get("last_error") or "").lower()
    return code not in ("running", "queued", "failed", "interrupted") and "断崖" not in error and "cliff" not in error


def _orphan_reason(db, rep, extract_base_paths, bases):
    rel = normalize_replica_rel_path(rep.origin_rel_path)
    # The ledger stores a prefix at the column limit but hashes the entire relative path.
    if (not rel or len(rep.origin_rel_path) in (750, 2048) or len(rep.replica_path) in (750, 2048)
            or rep.origin_path_hash != compute_origin_path_hash(rel)):
        return ""
    if rep.state == "orphaned":
        return "media_replicas_orphaned"
    aid = rep.origin_account_id
    if aid not in bases:
        account = db.get(DriveAccount, aid)
        if account is None:
            return "origin_account_deleted"
        bases[aid] = extract_base_paths(account) if _healthy_lsdir(db, aid) else None
    if bases[aid] is None:
        return ""
    paths = ["/" + rel] + [f"/{base}/{rel}" for bp in bases[aid] if (base := normalize_replica_rel_path(bp))]
    cache = DriveAccountLsdirCache
    # Even a digest hit with missing/ambiguous overflow text precludes proving absence.
    hit = db.scalar(select(cache.id).where(
        cache.account_id == aid, cache.is_dir.is_(False), cache_versions.match_paths(db, paths)).limit(1))
    return "" if hit is not None else "origin_missing_in_lsdir"


def _playable_account(account, default_policy):
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    from app.services.drive_account_roles import CORRUPTED_ACCOUNT_ROLE, extract_account_role_fields

    if not account or not account.enabled:
        return False
    config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    role = extract_account_role_fields(config)
    policy = role["master_playback_policy_explicit"] or default_policy
    return role["account_role"] != CORRUPTED_ACCOUNT_ROLE and not (
        role["account_role"] == "master" and policy == "master_storage_only")


def _whole_file_hashes(fields):
    """Keep native content_hash alongside named digests so neither can mask a conflict."""
    native = str(fields.get("content_hash") or "").strip().lower()
    tag, separator, value = native.partition(":")
    for algorithm, length in (("sha256", 64), ("sha1", 40), ("md5", 32)):
        digest = str(fields.get(algorithm) or "").strip().lower()
        if digest:
            yield algorithm, digest.removeprefix(f"{algorithm}:").strip()
        if separator and tag.strip().replace("-", "") == algorithm:
            yield algorithm, value.strip()
        elif len(native) == length and re.fullmatch(r"[0-9a-f]+", native):
            yield algorithm, native


@dataclass(frozen=True)
class _Survivor:
    account_id: int
    drive: str
    name: str
    path: str
    fid: str
    size: int
    hashes: frozenset[tuple[str, str]]
    cookie: str = field(repr=False)
    config_json: str | None = field(repr=False)

    def live(self):
        """Resolve every path component on the provider, bypassing cached FIDs."""
        from app.extensions.adapters.adapter_factory import AdapterFactory
        from app.extensions.runtime.adapter_registry import AdapterRegistry
        from app.services.lsdir_engine.profiles import get_drive_scan_profile
        from app.services.trash_verification import _live_lookup

        try:
            config = AdapterRegistry.parse_config_json(self.drive, self.config_json, self.cookie)
            adapter = AdapterFactory.create_adapter(
                self.drive, cookie=self.cookie, config=config, account_name=self.name, use_cache=False)
            if adapter.DRIVE_TYPE != self.drive or (not getattr(adapter, "is_active", False) and not adapter.init()):
                return False
            root = str(get_drive_scan_profile(self.drive).root_fid or "0")
            fid, row = _live_lookup(adapter, [self.path], root)[self.path]
            for algorithm, digest in _whole_file_hashes(row):
                if any(name == algorithm and expected != digest for name, expected in self.hashes):
                    return False
            return (fid == self.fid and str(row.get("fid")) == self.fid
                    and row.get("dir", row.get("is_dir")) is False and not row.get("is_dir")
                    and not row.get("deleted") and not row.get("trashed")
                    and str(row.get("size", row.get("file_size"))) == str(self.size))
        except Exception as exc:
            logger.debug("CAS survivor unverified account=%s error=%s", self.account_id, type(exc).__name__)
            return False


def _survivors(db, data, rep, scheduled, eligible):
    """Snapshot eligible objects for a live check outside the read transaction."""
    sources = data.get("sources", [])
    if not eligible or not sources or not all(isinstance(s, dict) for s in sources) or is_legacy_casx(data):
        return
    if normalize_replica_rel_path(data.get("rel_path")) != normalize_replica_rel_path(rep.origin_rel_path):
        return
    if not rep.file_size or str(data.get("size")) != str(rep.file_size):
        return
    target = rep.replica_account_id, rep.replica_fid
    matches = [s for s in sources if gc_source_pair(s) == target]
    if (len(matches) != 1 or not _is_replica_source(matches[0]) or matches[0].get("reused")
            or normalize_replica_rel_path(gc_source_path(matches[0])) != normalize_replica_rel_path(rep.replica_path)):
        return
    # Playback parses every account ID before ranking. A malformed sibling can
    # prevent even an otherwise eligible file from being selected.
    ids = [src.get("account_id") for src in sources]
    exclusions = data.get("excluded_account_ids") or []
    if not isinstance(exclusions, list) or any(
            value is not None and not str(value).isdecimal() for value in [*ids, *exclusions]):
        return
    excluded = {gc_int(i) for i in exclusions}
    after_prune = [s for s in sources if s is not matches[0]]
    kept = [s for s in after_prune if gc_source_pair(s) not in scheduled]
    # The orphan-pruning callback requires an origin to keep a nonlegacy manifest.
    if not _has_valid_origin_source(kept):
        return
    payloads = [data, dict(data, sources=after_prune)]
    if after_prune != kept:
        payloads.append(dict(data, sources=kept))
    policy = load_dl302_config(get_dl302_setting_readonly(db)).get("dl2_default_master_policy")
    ledger = dict(sha256=rep.content_sha256, sha1=rep.content_sha1, md5=rep.content_md5, content_hash=rep.content_hash)
    hashes = frozenset(_whole_file_hashes(data.get("hashes") or {})) | frozenset(_whole_file_hashes(ledger))
    cache = DriveAccountLsdirCache
    for src in kept:
        aid, fid = gc_source_pair(src)
        path = "/" + normalize_replica_rel_path(gc_source_path(src) or data.get("rel_path"))
        if (not aid or not fid or aid in excluded or src.get("state", "active") != "active"
                or path == "/" or any(p in (".", "..") for p in path.split("/"))):
            continue
        account = db.get(DriveAccount, aid)
        if not _playable_account(account, policy) or not _healthy_lsdir(db, aid):
            continue
        stmt = select(cache_versions.real_path(), cache.fid, cache.size, cache.drive_type).where(
            cache.account_id == aid, cache.is_dir.is_(False), cache.fid == fid,
            cache_versions.match_paths(db, [path]))
        if not any(real == path and actual == fid and size in (None, rep.file_size)
                   and (not drive or drive == account.drive_type) for real, actual, size, drive in db.execute(stmt)):
            continue
        if eligible(db, account, src, payloads, target):
            yield _Survivor(aid, account.drive_type, account.name, path, fid, rep.file_size, hashes,
                            account.cookie or "", account.config_json)


def _orphan_candidate(db, rep, path, root, extract_base_paths, bases, scheduled, store, eligible):
    if (rep.materialized_via in ("manual_mirror", "family_cloud")
            or "_legacy_casx" in normalize_replica_rel_path(rep.replica_path).lower().split("/")):
        return None, None
    reason = _orphan_reason(db, rep, extract_base_paths, bases)
    if not reason:
        return None, None
    account = db.get(DriveAccount, rep.replica_account_id)
    if not account or not account.enabled or account.drive_type != rep.replica_drive_type:
        return None, None
    data = read_gc_manifest(path)
    if not _manifest_identity_matches(store, path, data, root):
        return None, None
    snap, blocked = evaluate_remote_replica_for_delete(
        rep, eff_cas_root=root, acc_enabled_map={account.id: True}, reason=reason)
    if snap:
        try:
            survivors = list(_survivors(db, data, rep, scheduled, eligible))
        except Exception as exc:
            logger.warning("CAS playback eligibility unavailable: %s", type(exc).__name__)
            return None, None
        if not survivors:
            return None, None
        snap["_survivors"] = survivors
    return snap, blocked


def _still_orphan(db, path, store, root):
    data = read_gc_manifest(path)
    if (not _manifest_identity_matches(store, path, data, root) or is_dormant_manifest(data)
            or is_legacy_casx(data) or not all(isinstance(s, dict) for s in data["sources"])):
        return False
    aids = {gc_source_pair(s)[0] for s in data["sources"]}
    return 0 not in aids and not db.scalar(select(DriveAccount.id).where(
        DriveAccount.id.in_(aids), DriveAccount.enabled.is_(True)).limit(1))


def run_cleanup_orphan_cas_manifests(
    db: Any | None,
    *,
    dry_run: bool,
    include_remote_replicas: bool,
    store_dir: Path,
    list_orphan_paths: Callable[[Any], list[str]],
    extract_base_paths: Callable[[Any], list[str]],
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any],
    prune_after_remote_delete: Callable[[dict[str, Any], Path], None],
    eligible_survivor: Callable[..., bool] | None = None,
    session_bind: Any = None,
) -> dict[str, Any]:
    from app.db.session import session_scope

    paths: list[str] = []
    scan_error = ""
    deleted = 0
    remote_candidates: list[dict[str, Any]] = []
    remote_blocked: list[dict[str, Any]] = []
    remote_reclaimable_bytes = 0
    remote_deleted = remote_reclaimed_bytes = 0
    remote_errors: list[str] = []
    eff_cas_root = "/cas"
    planned: list[tuple[Path, dict[str, Any]]] = []
    deletable_snaps: list[tuple[Path, dict[str, Any], _Survivor]] = []
    scheduled: set[tuple[int, str]] = set()

    def _collect(rdb: Any) -> None:
        nonlocal paths, eff_cas_root, scan_error
        if store_dir.exists():
            try:
                paths = list_orphan_paths(rdb)
            except (ValueError, TypeError, OverflowError) as exc:
                logger.warning("CAS orphan listing invalid: %s", type(exc).__name__)
                scan_error = "清单信息无效，已跳过本次孤儿清理"
                return
        eff_cas_root = _configured_root(rdb)
        if not include_remote_replicas:
            return

        index = _orphan_manifest_index(store_dir)
        bases = {}
        for rep in rdb.scalars(select(MediaReplica).where(*_backup_filters())):
            aid = rep.replica_account_id
            path = _sole_orphan_manifest(index, aid, rep.replica_fid, rep.replica_path, rep.origin_rel_path)
            if not path:
                continue
            snap, blocked = _orphan_candidate(rdb, rep, path, eff_cas_root, extract_base_paths, bases,
                                              scheduled, store_dir, eligible_survivor)
            if blocked is not None:
                remote_blocked.append(blocked)
            elif snap is not None:
                planned.append((path, snap))
                scheduled.add((aid, rep.replica_fid))

    if db is not None:
        _collect(db)
    else:
        with session_scope(bind=session_bind, auto_commit=False) as rdb:
            _collect(rdb)

    for path, snap in planned:
        survivor = next((s for s in snap.pop("_survivors") if s.live()), None)
        if survivor:
            remote_reclaimable_bytes += int(snap["file_size"])
            remote_candidates.append(_public_candidate(snap))
            deletable_snaps.append((path, snap, survivor))

    if not dry_run and store_dir.exists() and not store_dir.is_symlink() and paths:
        for rel in paths:
            target = resolve_safe_cas_target(store_dir, rel)
            if target is None:
                continue
            try:
                with lock_for_path(target, eff_cas_root):
                    if store_dir.is_symlink() or resolve_safe_cas_target(store_dir, rel) != target:
                        continue
                    with session_scope(bind=db.get_bind() if db is not None else session_bind, auto_commit=False) as reader:
                        if not _still_orphan(reader, target, store_dir, eff_cas_root):
                            continue
                    target.unlink()
                    deleted += 1
                    adjust_file_count(target, -1)
            except OSError as exc:
                logger.warning("delete orphan cas manifest failed path=%s err=%s", rel, exc)

    if not dry_run and deletable_snaps:
        bind = db.get_bind() if db is not None else session_bind
        evicted = set()
        for target, snap, survivor in deletable_snaps:
            rel = target.relative_to(store_dir.resolve())
            with lock_for_path(target, eff_cas_root):
                if store_dir.is_symlink() or resolve_safe_cas_target(store_dir, rel) != target:
                    continue
                if not survivor.live():
                    continue

                def still_exclusive(reader):
                    # Run in the fresh trash session under both locks, after the live probe.
                    rep = reader.scalar(select(MediaReplica).where(
                        MediaReplica.id == snap["replica_id"], *_backup_filters()))
                    if not rep or _configured_root(reader) != eff_cas_root:
                        return False
                    current, _ = _orphan_candidate(reader, rep, target, eff_cas_root, extract_base_paths, {},
                                                   scheduled, store_dir, eligible_survivor)
                    if not current or survivor not in current.pop("_survivors") or current != snap:
                        return False
                    return _sole_orphan_manifest(
                        _orphan_manifest_index(store_dir), snap["replica_account_id"], snap["replica_fid"],
                        snap["replica_path"], snap["origin_rel_path"]) == target

                count, size, errors, marked = execute_safe_remote_cas_deletes(
                    None, [snap], trigger="cas_orphan_cleanup", reason="CAS 孤儿远端副本清理",
                    eff_cas_root=eff_cas_root, scrub_err=scrub_err, evict_account_path=evict_account_path,
                    orphan_check=still_exclusive,
                    on_remote_deleted=lambda s: prune_after_remote_delete(s, target), session_bind=bind,
                )
                remote_deleted += count
                remote_reclaimed_bytes += size
                remote_errors.extend(errors)
                if marked:
                    evicted.add(snap["replica_account_id"])
        evict_cas_dataplane(evicted)

    return {
        "ok": not scan_error,
        "dry_run": bool(dry_run),
        "include_remote_replicas": bool(include_remote_replicas),
        "orphan_count": len(paths),
        "deleted": deleted,
        "paths": paths[:50],
        "remote_candidate_count": len(remote_candidates),
        "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates[:100],
        "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes,
        "remote_blocked": remote_blocked[:50],
        "remote_errors": remote_errors[:20],
        "message": scan_error or (
            f"[预览] 发现 {len(paths)} 份孤儿 .cas 清单"
            + (f"、{len(remote_candidates)} 个可回收远端副本（{remote_reclaimable_bytes} B）" if include_remote_replicas else "")
            if dry_run
            else f"已安全清理 {deleted} / {len(paths)} 份孤儿 .cas 清单"
            + (f"及 {remote_deleted} / {len(remote_candidates)} 个远端副本" if include_remote_replicas else "")
        ),
    }


def run_delete_single_cas_asset(
    db: Any | None,
    *,
    store_rel_path: str,
    delete_remote_replicas: bool,
    dry_run: bool,
    store_dir: Path,
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any],
    clear_cooldown: Callable[[], None],
    session_bind: Any = None,
) -> dict[str, Any]:
    from app.db.session import session_scope

    clean_rel = str(store_rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel or ".." in PurePosixPath(clean_rel).parts or not clean_rel.lower().endswith(".cas"):
        raise ValueError("非法的 CAS 清单相对路径")
    if store_dir.is_symlink():
        raise ValueError("非法的 CAS 存储根目录")
    target = resolve_safe_cas_target(store_dir, clean_rel)
    if target is None or not target.is_file():
        raise ValueError("指定的 CAS 清单不存在、为符号链接或越界")

    try:
        manifest = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("read cas manifest for single delete failed path=%s err=%s", clean_rel, exc)
        manifest = {}
    manifest = manifest if isinstance(manifest, dict) else {}
    sources = [s for s in (manifest.get("sources") or []) if isinstance(s, dict)]
    rel_path = str(manifest.get("rel_path") or clean_rel[:-4])
    name = str(manifest.get("name") or PurePosixPath(rel_path).name)
    norm_rel = normalize_replica_rel_path(rel_path)
    origin = next((s for s in sources if s.get("role") == "origin"), {})
    origin_aid = gc_int(manifest.get("origin_account_id") or origin.get("account_id"))

    replica_ids_all: list[int] = []
    remote_candidates: list[dict[str, Any]] = []
    remote_blocked: list[dict[str, Any]] = []
    deletable_snaps: list[dict[str, Any]] = []
    remote_reclaimable_bytes = 0
    eff_cas_root = "/cas"
    evict_targets: list[tuple[int, str]] = []

    def _collect(rdb: Any) -> None:
        nonlocal eff_cas_root, remote_reclaimable_bytes
        eff_cas_root = _configured_root(rdb)
        acc_enabled_map = {int(a.id): bool(a.enabled) for a in rdb.execute(select(DriveAccount)).scalars().all()}
        rep_source_keys = {gc_source_pair(s) for s in sources if _is_replica_source(s)}
        evict_targets.extend((gc_int(s.get("account_id")), gc_source_path(s)) for s in sources)
        for rep in rdb.scalars(select(MediaReplica).where(*_backup_filters())):
            if not (
                (int(rep.replica_account_id), str(rep.replica_fid or "").strip()) in rep_source_keys
                or (origin_aid > 0 and rep.origin_account_id == origin_aid
                    and normalize_replica_rel_path(rep.origin_rel_path) == norm_rel)
            ):
                continue
            replica_ids_all.append(int(rep.id))
            evict_targets.append((int(rep.replica_account_id), str(rep.replica_path or "")))
            if delete_remote_replicas:
                snap, blocked = evaluate_remote_replica_for_delete(
                    rep, eff_cas_root=eff_cas_root, acc_enabled_map=acc_enabled_map,
                    reason="manual_single_cas_delete", enforce_cas_root_block=True,
                )
                if blocked is not None:
                    remote_blocked.append(blocked)
                elif snap is not None:
                    remote_reclaimable_bytes += int(snap["file_size"])
                    remote_candidates.append(_public_candidate(snap))
                    deletable_snaps.append(snap)

    if db is not None:
        _collect(db)
    else:
        with session_scope(bind=session_bind, auto_commit=False) as rdb:
            _collect(rdb)

    deleted_manifest = False
    remote_deleted = remote_reclaimed_bytes = 0
    remote_errors: list[str] = []
    replicas_marked_deleted = 0
    if not dry_run:
        with lock_for_path(target, eff_cas_root):
            if target.is_file():
                target.unlink()
                adjust_file_count(target, -1)
                deleted_manifest = True
        marked_remote_ids: set[int] = set()
        if delete_remote_replicas and deletable_snaps:
            remote_deleted, remote_reclaimed_bytes, remote_errors, marked_remote_ids = execute_safe_remote_cas_deletes(
                db, deletable_snaps, trigger="cas_asset_delete", reason="主动删除 CAS 秒传副本",
                eff_cas_root=eff_cas_root, scrub_err=scrub_err, evict_account_path=evict_account_path, session_bind=session_bind,
            )
        replicas_marked_deleted = (len(marked_remote_ids) if delete_remote_replicas else
                                   mark_replica_ids_deleted(db, replica_ids_all, session_bind=session_bind))
        evict_cas_dataplane({origin_aid, *(a for a, _ in evict_targets)}, norm_rel)
        for e_aid, e_path in evict_targets:
            if e_aid and e_path:
                evict_account_path(e_aid, e_path)
        evict_account_path(0, norm_rel)
        clear_cooldown()

    return {
        "ok": not (delete_remote_replicas and not dry_run and replicas_marked_deleted < len(replica_ids_all)),
        "dry_run": bool(dry_run), "store_rel_path": clean_rel, "rel_path": rel_path, "name": name,
        "delete_remote_replicas": bool(delete_remote_replicas), "deleted_manifest": deleted_manifest,
        "replica_records_count": len(replica_ids_all), "replicas_marked_deleted": replicas_marked_deleted,
        "remote_candidate_count": len(remote_candidates), "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates[:100], "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes, "remote_blocked": remote_blocked[:50], "remote_errors": remote_errors[:20],
        "message": (
            f"[预览] 将移除 1 份本地 .cas 清单与 {len(replica_ids_all)} 条备源台账"
            + (f"、回收 {len(remote_candidates)} 个远端 /cas/ 副本" if delete_remote_replicas else "")
            + "（绝不触碰主盘原片）"
            if dry_run
            else f"已移除本地 .cas 清单与 {replicas_marked_deleted} 条备源台账"
            + (f"，并移入回收站 {remote_deleted} 个远端 /cas/ 副本" if delete_remote_replicas else "")
        ),
    }


def _backup_filters(account_id: int | None = None):
    filters = (MediaReplica.replica_role == "cas_backup", MediaReplica.state.in_(("active", "orphaned")))
    return filters if account_id is None else (*filters, MediaReplica.replica_account_id == account_id)


def run_remove_cas_backup_account_replicas(
    db: Any | None,
    *,
    account_id: int,
    delete_remote_replicas: bool,
    dry_run: bool,
    store_dir: Path,
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    atomic_write_json: Callable[[Path, dict[str, Any]], None],
    now_iso: Callable[[], str],
    scrub_err: Callable[..., str],
    evict_account: Callable[[int], Any],
    evict_account_path: Callable[[int, str], Any],
    clear_cooldown: Callable[[], None],
    session_bind: Any = None,
) -> dict[str, Any]:
    from app.db.session import session_scope

    aid = int(account_id or 0)
    if aid <= 0:
        raise ValueError("account_id 必须为正整数")
    eff_cas_root = "/cas"
    acc_name = f"#{aid}"
    acc_drive = ""
    manifests_to_update: list[Path] = []
    manifests_to_remove: list[Path] = []
    preview_paths: list[str] = []
    replica_ids_all: list[int] = []
    remote_candidates: list[dict[str, Any]] = []
    remote_blocked: list[dict[str, Any]] = []
    deletable_snaps: list[dict[str, Any]] = []
    remote_reclaimable_bytes = 0

    def selected_source(src):
        role = str(src.get("role") or "").strip().lower()
        replica_role = str(src.get("replica_role") or "").strip().lower()
        return (int(src.get("account_id") or 0) == aid and _is_replica_source(src)
                and role not in ("origin", "sub_player") and replica_role in ("", "cas_backup"))

    def _collect(rdb: Any) -> None:
        nonlocal eff_cas_root, acc_name, acc_drive, remote_reclaimable_bytes
        eff_cas_root = _configured_root(rdb)
        accounts = rdb.execute(select(DriveAccount)).scalars().all()
        acc_enabled_map = {int(a.id): bool(a.enabled) for a in accounts}
        for a in accounts:
            if int(a.id) == aid:
                acc_name = str(a.name or f"#{aid}")
                acc_drive = str(a.drive_type or "")
                break
        if store_dir.exists() and not store_dir.is_symlink():
            store_root = store_dir.resolve()
            for cf in sorted(store_root.rglob("*.cas")):
                try:
                    rel_cf = str(cf.relative_to(store_root)).replace("\\", "/")
                except ValueError as exc:
                    logger.debug("cas relative_to skipped path=%s err=%s", cf, exc)
                    continue
                safe_cf = resolve_safe_cas_target(store_dir, rel_cf)
                if safe_cf is None or not safe_cf.is_file():
                    continue
                try:
                    data = json.loads(safe_cf.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.debug("read cas manifest skip path=%s err=%s", safe_cf, exc)
                    continue
                if not isinstance(data, dict):
                    continue
                sources = [s for s in (data.get("sources") or []) if isinstance(s, dict)]
                if not any(selected_source(s) for s in sources):
                    continue
                kept = [s for s in sources if not selected_source(s)]
                preview_paths.append(rel_cf)
                # 仅解绑选中的备盘，保留其他源及排除记录，包括只剩备盘的清单。
                if kept:
                    manifests_to_update.append(safe_cf)
                else:
                    manifests_to_remove.append(safe_cf)
        rows = rdb.execute(
            select(MediaReplica).where(*_backup_filters(aid))
        ).scalars().all()
        for rep in rows:
            replica_ids_all.append(int(rep.id))
            if delete_remote_replicas:
                snap, blocked = evaluate_remote_replica_for_delete(
                    rep, eff_cas_root=eff_cas_root, acc_enabled_map=acc_enabled_map,
                    reason="manual_remove_backup_account", enforce_cas_root_block=True,
                )
                if snap is None and blocked is None:
                    blocked = {"replica_id": int(rep.id), "reason": "缺少远端文件标识，无法确认删除"}
                if blocked is not None:
                    remote_blocked.append(blocked)
                elif snap is not None:
                    remote_reclaimable_bytes += int(snap["file_size"])
                    remote_candidates.append(_public_candidate(snap))
                    deletable_snaps.append(snap)

    if db is not None:
        _collect(db)
    else:
        with session_scope(bind=session_bind, auto_commit=False) as rdb:
            _collect(rdb)

    updated_cnt = removed_cnt = remote_deleted = remote_reclaimed_bytes = replicas_marked_deleted = 0
    remote_errors: list[str] = []
    if not dry_run:
        for cf in manifests_to_remove + manifests_to_update:
            with lock_for_path(cf, eff_cas_root):
                if not cf.is_file():
                    continue
                try:
                    data = json.loads(cf.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.debug("reload cas for backup strip skip path=%s err=%s", cf, exc)
                    continue
                if not isinstance(data, dict):
                    continue
                sources = [s for s in (data.get("sources") or []) if isinstance(s, dict)]
                kept = [s for s in sources if not selected_source(s)]
                if len(kept) == len(sources):
                    continue
                if not kept:
                    cf.unlink()
                    adjust_file_count(cf, -1)
                    removed_cnt += 1
                    continue
                data["sources"] = kept
                data["excluded_account_ids"] = sorted({int(x) for x in (data.get("excluded_account_ids") or []) if int(x or 0) > 0} | {aid})
                data["updated_at"] = now_iso()
                atomic_write_json(cf, data)
                updated_cnt += 1
        marked_remote_ids: set[int] = set()
        if delete_remote_replicas and deletable_snaps:
            remote_deleted, remote_reclaimed_bytes, remote_errors, marked_remote_ids = execute_safe_remote_cas_deletes(
                db, deletable_snaps, trigger="cas_remove_backup_account", reason=f"按备盘移除 CAS 副本 ({acc_name})",
                eff_cas_root=eff_cas_root, scrub_err=scrub_err, evict_account_path=evict_account_path, session_bind=session_bind,
            )
        replicas_marked_deleted = (len(marked_remote_ids) if delete_remote_replicas else
                                   mark_replica_ids_deleted(db, replica_ids_all, session_bind=session_bind,
                                                            backup_account=aid))
        evict_account(aid)
        evict_cas_dataplane({aid})
        clear_cooldown()

    failed = len(replica_ids_all) - replicas_marked_deleted if delete_remote_replicas and not dry_run else 0
    return {
        "ok": not failed, "dry_run": bool(dry_run), "account_id": aid, "account_name": acc_name, "drive_type": acc_drive,
        "remote_failed": failed, "remote_blocked_count": len(remote_blocked),
        "delete_remote_replicas": bool(delete_remote_replicas),
        "manifests_to_update": len(manifests_to_update), "manifests_to_remove": len(manifests_to_remove),
        "manifests_updated": updated_cnt, "manifests_removed": removed_cnt, "paths": preview_paths[:50],
        "replica_records_count": len(replica_ids_all), "replicas_marked_deleted": replicas_marked_deleted,
        "remote_candidate_count": len(remote_candidates), "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates[:100], "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes, "remote_blocked": remote_blocked[:50], "remote_errors": remote_errors[:20],
        "message": (
            f"[预览] 备盘 {acc_name}：更新 {len(manifests_to_update)} 份 / 移除 {len(manifests_to_remove)} 份 .cas"
            + (f"、尝试回收 {len(remote_candidates)} 个远端副本，拦截 {len(remote_blocked)} 个"
               if delete_remote_replicas else f"、仅解绑 {len(replica_ids_all)} 条台账")
            if dry_run
            else f"已移除备盘 {acc_name}：更新 {updated_cnt} 份 / 移除 {removed_cnt} 份 .cas、清理 {replicas_marked_deleted} 条台账"
            + (f"，已回收 {remote_deleted} 个远端副本，失败 {failed} 条已保留台账" if delete_remote_replicas else "，未删除远端文件")
        ),
    }


MAX_CAS_BATCH_DELETE = 200


def run_batch_delete_cas_assets(
    db: Any | None,
    *,
    store_rel_paths: list[str],
    delete_remote_replicas: bool,
    dry_run: bool,
    store_dir: Path,
    lock_for_path: Callable[[Path, str], Any],
    adjust_file_count: Callable[[Path, int], None],
    scrub_err: Callable[..., str],
    evict_account_path: Callable[[int, str], Any],
    clear_cooldown: Callable[[], None],
    session_bind: Any = None,
) -> dict[str, Any]:
    """批量删除多条选中 CAS 资产：空数组严格返回 0 条拒全库、上限 200 条、逐条路径穿越/软链校验与迅雷/光鸭物理强删阻断。"""
    raw_list = list(store_rel_paths or [])
    deduped: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        raw_str = str(item or "").strip()
        if not raw_str:
            continue
        if raw_str.startswith("/") or raw_str.startswith("\\") or "\\" in raw_str:
            raise ValueError(f"非法的 CAS 清单相对路径：{raw_str}")
        clean_rel = raw_str.replace("\\", "/")
        parts = PurePosixPath(clean_rel).parts
        if not parts or any(part in ("", ".", "..") for part in parts) or not clean_rel.lower().endswith(".cas"):
            raise ValueError(f"非法的 CAS 清单相对路径：{raw_str}")
        if clean_rel not in seen:
            seen.add(clean_rel)
            deduped.append(clean_rel)

    if not deduped:
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "delete_remote_replicas": bool(delete_remote_replicas),
            "requested_count": 0,
            "matched_count": 0,
            "deleted_manifests": 0,
            "replica_records_count": 0,
            "replicas_marked_deleted": 0,
            "remote_candidate_count": 0,
            "remote_reclaimable_bytes": 0,
            "remote_candidates": [],
            "remote_deleted": 0,
            "remote_reclaimed_bytes": 0,
            "remote_blocked": [],
            "remote_errors": [],
            "skipped": [],
            "paths": [],
            "message": "未选中任何有效 CAS 资产，已安全跳过（0 条）",
        }

    if len(deduped) > MAX_CAS_BATCH_DELETE:
        raise ValueError(f"单次批量删除上限为 {MAX_CAS_BATCH_DELETE} 条，请分批操作")
    if store_dir.is_symlink():
        raise ValueError("非法的 CAS 存储根目录")

    valid_rels: list[str] = []
    skipped: list[dict[str, str]] = []
    for rel in deduped:
        target = resolve_safe_cas_target(store_dir, rel)
        if target is None:
            raise ValueError(f"指定的 CAS 清单路径为符号链接或越界：{rel}")
        if not target.is_file():
            skipped.append({"store_rel_path": rel, "reason": "清单文件不存在"})
            continue
        valid_rels.append(rel)

    deleted_manifests = 0
    replica_records_count = 0
    replicas_marked_deleted = 0
    remote_candidate_count = 0
    remote_reclaimable_bytes = 0
    remote_candidates: list[dict[str, Any]] = []
    remote_deleted = 0
    remote_reclaimed_bytes = 0
    remote_blocked: list[dict[str, Any]] = []
    remote_errors: list[str] = []

    for rel in valid_rels:
        res = run_delete_single_cas_asset(
            db,
            store_rel_path=rel,
            delete_remote_replicas=bool(delete_remote_replicas),
            dry_run=bool(dry_run),
            store_dir=store_dir,
            lock_for_path=lock_for_path,
            adjust_file_count=adjust_file_count,
            scrub_err=scrub_err,
            evict_account_path=evict_account_path,
            clear_cooldown=clear_cooldown,
            session_bind=session_bind,
        )
        if res.get("deleted_manifest"):
            deleted_manifests += 1
        replica_records_count += int(res.get("replica_records_count") or 0)
        replicas_marked_deleted += int(res.get("replicas_marked_deleted") or 0)
        remote_candidate_count += int(res.get("remote_candidate_count") or 0)
        remote_reclaimable_bytes += int(res.get("remote_reclaimable_bytes") or 0)
        remote_deleted += int(res.get("remote_deleted") or 0)
        remote_reclaimed_bytes += int(res.get("remote_reclaimed_bytes") or 0)
        if len(remote_candidates) < 100:
            remote_candidates.extend((res.get("remote_candidates") or [])[: 100 - len(remote_candidates)])
        if len(remote_blocked) < 50:
            remote_blocked.extend((res.get("remote_blocked") or [])[: 50 - len(remote_blocked)])
        if len(remote_errors) < 30:
            remote_errors.extend((res.get("remote_errors") or [])[: 30 - len(remote_errors)])

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "delete_remote_replicas": bool(delete_remote_replicas),
        "requested_count": len(deduped),
        "matched_count": len(valid_rels),
        "deleted_manifests": deleted_manifests,
        "replica_records_count": replica_records_count,
        "replicas_marked_deleted": replicas_marked_deleted,
        "remote_candidate_count": remote_candidate_count,
        "remote_reclaimable_bytes": remote_reclaimable_bytes,
        "remote_candidates": remote_candidates,
        "remote_deleted": remote_deleted,
        "remote_reclaimed_bytes": remote_reclaimed_bytes,
        "remote_blocked": remote_blocked,
        "remote_errors": remote_errors,
        "skipped": skipped[:50],
        "paths": valid_rels[:50],
        "message": (
            f"[预演] 将移除 {len(valid_rels)} 份本地 .cas 清单与 {replica_records_count} 条备源台账"
            + (f"、回收 {remote_candidate_count} 个远端 /cas/ 副本" if delete_remote_replicas else "")
            + "（绝不触碰主盘原片）"
            if dry_run
            else f"已批量移除 {deleted_manifests} 份本地 .cas 清单与 {replicas_marked_deleted} 条备源台账"
            + (f"，并移入回收站 {remote_deleted} 个远端 /cas/ 副本" if delete_remote_replicas else "")
        ),
    }


def gc_int(value: Any) -> int:
    try:
        return max(0, int(value)) if not isinstance(value, bool) else 0
    except (ValueError, TypeError, OverflowError) as exc:
        logger.debug("CAS invalid numeric field: %s", type(exc).__name__)
        return 0


def has_gc_fingerprint(data: dict) -> bool:
    hashes = data.get("hashes")
    if not isinstance(hashes, dict):
        return False
    size = gc_int(data.get("size") or hashes.get("size"))
    if not size or (hashes.get("size") and size != gc_int(hashes["size"])):
        return False
    return any(isinstance(hashes.get(k), str) and re.fullmatch(rf"[a-fA-F0-9]{{{n}}}", hashes[k].strip())
               for k, n in (("md5", 32), ("sha1", 40)))


def is_dormant_manifest(data: dict) -> bool:
    return data.get("dormant_by_gc") is True and has_gc_fingerprint(data)


def read_gc_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("sources"), list):
            return data
    except (ValueError, OSError) as exc:
        logger.debug("CAS manifest unavailable: %s", type(exc).__name__)
    return {}


def gc_manifest_paths(store: Path):
    """Stream local registrations. Provider listings are used only to verify a selected object."""
    if not store.is_dir() or store.is_symlink():
        return
    for path in store.rglob("*.cas"):
        safe = resolve_safe_cas_target(store, path.relative_to(store))
        if safe and safe.is_file():
            yield safe


def gc_source_pair(src: dict) -> tuple[int, str]:
    return gc_int(src.get("account_id")), str(src.get("fid") or src.get("file_id") or "").strip()


def gc_source_path(src: dict) -> str:
    return str(src.get("path") or src.get("remote_path") or "").strip()


def gc_source_live(src: dict, enabled: set[int]) -> bool:
    aid, fid = gc_source_pair(src)
    return bool(aid in enabled and (fid or gc_source_path(src)) and src.get("state", "active") == "active")


def gc_source_timestamp(value: Any) -> float:
    if not value:
        return 0.0
    try:
        if isinstance(value, (float, int)):
            return float(value) if 0 < value < 253402300800 else 0.0
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return max(0.0, (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())
    except (ValueError, TypeError, OSError, OverflowError) as exc:
        logger.debug("CAS invalid timestamp: %s", type(exc).__name__)
        return 0.0


def _finish_gc_claim(snap, bind):
    """A concurrent rematerialization can have reused this row for a different fid."""
    from sqlalchemy import update
    from app.db.session import session_scope

    rep = MediaReplica
    with session_scope(bind=bind) as writer:
        writer.execute(update(rep).where(
            rep.id == snap["replica_id"], rep.state == "evicting", rep.replica_role == "cas_backup",
            rep.replica_account_id == snap["replica_account_id"],
            rep.replica_fid == snap["replica_fid"], rep.replica_path == snap["replica_path"],
        ).values(state="deleted", updated_at=datetime.now(timezone.utc)))


def _verified_gc_adapter(snap, root, bind):
    """An old registration cannot authorize removal of a moved object or a replacement."""
    from app.db.session import session_scope
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.adapters.replica_directory import replica_directory
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    from app.services.lsdir_engine.profiles import get_drive_scan_profile

    path = snap["replica_path"]
    if not _is_remote_path_within_cas_root(path, root):
        raise ValueError("CAS path outside managed root")
    with session_scope(bind=bind, auto_commit=False) as db:
        account = db.get(DriveAccount, snap["replica_account_id"])
        if not account or not account.enabled or account.drive_type != snap["replica_drive_type"]:
            raise ValueError("CAS target unavailable")
        drive, name, cookie = account.drive_type, account.name, account.cookie
        generation = (account.id, account.credential_epoch)
        config = AdapterRegistry.parse_config_json(drive, account.config_json, cookie)
    adapter = AdapterFactory.create_adapter(drive, cookie=cookie or "", config=config, account_name=name,
                                            generation=generation)
    if not getattr(adapter, "is_active", False) and adapter.init() is False:
        raise ValueError("CAS adapter unavailable")
    root_fid = str(get_drive_scan_profile(drive).root_fid or "0")

    class Directory:
        def ls_dir(self, parent):
            # replica_directory uses a logical "0" root, including providers whose physical root is "/".
            if parent != "0" or root_fid == "0":
                return adapter.ls_dir(parent)
            reply = adapter.ls_dir(root_fid)
            data = reply.get("data") or {}
            if not isinstance(data.get("list"), list):
                raise ValueError("unverified root directory")
            rows = [dict(row) for row in data["list"]]
            for row in rows:
                for key in ("parent_fid", "pid", "pdir_fid"):
                    if row.get(key) == root_fid:
                        row[key] = "0"
            return dict(reply, data=dict(data, list=rows))

    parent, leaf = normalize_replica_rel_path(path).rsplit("/", 1)
    chain, entries = replica_directory(Directory(), "/" + parent, confirm_ancestors=True)
    matches = [r for r in entries if (r.get("file_name") or r.get("name")) == leaf]
    if len(matches) != 1:
        raise ValueError("CAS object missing or ambiguous")
    row = matches[0]
    if (str(row.get("fid") or row.get("file_id") or row.get("id") or "") != snap["replica_fid"]
            or row.get("dir") or row.get("is_dir") or not snap["file_size"]
            or gc_int(row.get("size") or row.get("file_size")) != snap["file_size"]
            or any(str(row[k]) != chain[-1] for k in ("parent_fid", "pid", "pdir_fid") if row.get(k) is not None)):
        raise ValueError("CAS object identity changed")
    return adapter
