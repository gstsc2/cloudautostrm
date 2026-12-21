"""115 单集漏集补全：真实媒体库已入库来源（StrmManifestEntry + StrmScrapeItem）索引查询与批量预取上下文。"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path, PurePosixPath
import posixpath
import re
from typing import Any, Mapping, Sequence

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.strm_manifest_entry import StrmManifestEntry
from app.models.strm_scrape import StrmScrapeItem
from app.models.task import Task
from app.services.dl302_strm_parts.manifest_paths import effective_manifest_rel_path
from app.services.drama_cross_progress import filter_sources
from app.services.drama_episode_slot import is_sample_filename
from app.services.drama_progress_index import MAIN_CONTENT_VARIANT, extract_progress_entry_from_file
from app.services.drama_slot_v2_store import query_slots

logger = logging.getLogger(__name__)


def _pos_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    s = str(val).strip()
    if s.isdigit():
        iv = int(s)
        return iv if iv > 0 else None
    return None


@dataclass(slots=True)
class GapFillBatchContext:
    """批量进度摘要预取上下文：消除任务循环内 N 次单查与 StrmManifestEntry 全表扫。"""

    accounts_by_name: dict[str, DriveAccount]
    v2_slots_by_task: dict[int, list[Any]]
    scraped_by_work: dict[tuple[int, int], set[tuple[int, int]]]
    manifest_rels_by_task: dict[int, list[str]]
    verified_manifest_rels: dict[int, list[str]] = field(default_factory=dict)


def _escape_like(text: str) -> str:
    return str(text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _load_strm_meta(db: Session) -> dict[str, Any]:
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts import manifest_store as mstore

    try:
        config = strm.load_effective_strm_config(db, create_if_missing=False)
    except Exception as exc:
        logger.debug("drama_gap_fill load_effective_strm_config skipped: %s", exc)
        return {"config": {}, "active_root_mode": None, "layout": "account"}
    mode = strm._normalize_strm_mode(config.get("strm_mode"))
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if mode == "auto":
        layout = "flat"
    if layout not in {"account", "flat"}:
        layout = "account"
    root_dir = str(config.get("strm_root_dir") or "").strip()
    active_rm: tuple[str, str] | None = None
    if root_dir:
        try:
            active_rm = (mstore.compute_strm_root_key(Path(root_dir).resolve()), mode)
        except Exception as exc:
            logger.debug("drama_gap_fill compute_strm_root_key skipped: %s", exc)
            active_rm = None
    return {"config": config, "active_root_mode": active_rm, "layout": layout}


def _build_task_strm_prefixes(account: DriveAccount, savepath: str, strm_meta: Mapping[str, Any]) -> list[str]:
    from app.services import dl302_strm as strm
    from app.services.dl302_settings import extract_strm_preserve_scan_root
    from app.services.dl302_strm_parts.streaming_writer import scope_scan_output

    sp_clean = str(savepath or "").strip().replace("\\", "/").strip("/")
    if not sp_clean:
        return []
    acc_name = str(getattr(account, "name", "") or "").strip()
    acc_dir = strm._sanitize_path_segment(acc_name or f"account-{getattr(account, 'id', 0)}")
    layout = str(strm_meta.get("layout") or "account")
    config = strm_meta.get("config") if isinstance(strm_meta.get("config"), Mapping) else {}
    prefixes: list[str] = []
    seen: set[str] = set()

    def _add(raw_p: str) -> None:
        norm = str(raw_p or "").replace("\\", "/").strip("/")
        if norm and norm not in seen:
            seen.add(norm)
            prefixes.append(norm)

    if config:
        try:
            norm_full = strm._normalize_relative_media_path(f"/{sp_clean}")
            output_subdir = strm.extract_dl302_strm_output_subdir(account)
            preserve = extract_strm_preserve_scan_root(account)
            for src in strm.list_account_strm_sources(dict(config), account, include_staging=False):
                rel_dir = strm._to_relative_media_path(norm_full, src.scan_base_path)
                if not rel_dir:
                    continue
                scoped = scope_scan_output(output_subdir, src.scan_base_path, rel_dir, preserve)
                out_key = scoped if layout == "flat" else strm._join_relative_output(acc_dir, scoped)
                parts = [p for p in PurePosixPath(str(out_key).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
                if parts:
                    _add(str(PurePosixPath(*strm._safe_strm_path_parts(parts))))
        except Exception as exc:
            logger.debug("drama_gap_fill build strm source prefix skipped: %s", exc)

    _add(f"{acc_dir}/{sp_clean}")
    if acc_name and acc_name != acc_dir:
        _add(f"{acc_name}/{sp_clean}")
    _add(sp_clean)
    sp_parts = [p for p in sp_clean.split("/") if p]
    if len(sp_parts) >= 3:
        tail = "/".join(sp_parts[1:])
        _add(f"{acc_dir}/{tail}")
        _add(tail)
    return prefixes


def _resolve_manifest_root_modes(
    db: Session,
    account_ids: Sequence[int],
    active_root_mode: tuple[str, str] | None,
) -> list[tuple[str, str]]:
    acc_ids = sorted({int(a) for a in account_ids if a is not None and int(a) > 0})
    if not acc_ids:
        return []
    acc_cond = or_(StrmManifestEntry.account_id.in_(acc_ids), StrmManifestEntry.account_id.is_(None))
    if active_root_mode is not None:
        rk, md = active_root_mode
        hit = db.scalar(
            select(StrmManifestEntry.id)
            .where(StrmManifestEntry.root_key == rk, StrmManifestEntry.mode == md, acc_cond)
            .limit(1)
        )
        if hit is not None:
            return [(rk, md)]
    rows = db.execute(
        select(StrmManifestEntry.root_key, StrmManifestEntry.mode).where(acc_cond).distinct()
    ).all()
    return [(str(rk), str(md)) for rk, md in rows if rk and md]


def _fetch_manifest_rels_by_prefixes(
    db: Session,
    *,
    root_modes: Sequence[tuple[str, str]],
    account_ids: Sequence[int],
    prefixes: Sequence[str],
) -> list[tuple[int | None, str]]:
    if not root_modes or not account_ids or not prefixes:
        return []
    acc_ids = sorted({int(a) for a in account_ids if a is not None and int(a) > 0})
    acc_cond = or_(StrmManifestEntry.account_id.in_(acc_ids), StrmManifestEntry.account_id.is_(None))
    rel_expr = effective_manifest_rel_path(StrmManifestEntry)
    out: list[tuple[int | None, str]] = []
    uniq_prefixes = list(dict.fromkeys(p.strip("/") for p in prefixes if p and p.strip("/")))
    for rk, md in root_modes:
        for idx in range(0, len(uniq_prefixes), 20):
            chunk = uniq_prefixes[idx : idx + 20]
            like_clauses = []
            for p in chunk:
                esc = _escape_like(p)
                like_clauses.append(rel_expr.like(f"{esc}/%", escape="\\"))
                like_clauses.append(rel_expr.like(f"/{esc}/%", escape="\\"))
            rows = db.execute(
                select(StrmManifestEntry.account_id, rel_expr).where(
                    StrmManifestEntry.root_key == rk,
                    StrmManifestEntry.mode == md,
                    acc_cond,
                    or_(*like_clauses),
                )
            ).all()
            for aid, rpath in rows:
                if rpath:
                    out.append((int(aid) if aid is not None else None, str(rpath).replace("\\", "/").lstrip("/")))
    return out


def matches_library_work(task, rel: str, *, require_tmdb=False) -> bool:
    """A title is a hint for browsing. Only an unambiguous tag proves manifest identity."""
    ids = set(re.findall(r"(?i)(?<![a-z0-9])tmdb(?:id)?[ :=_-]*(\d+)(?![a-z0-9])", rel))
    tmdb = _pos_int(getattr(task, "tmdb_id", None))
    if require_tmdb or (ids and tmdb):
        return bool(tmdb and ids == {str(tmdb)})
    title = str(getattr(task, "taskname", "") or "").strip()

    def key(s):
        return re.sub(r"[\s._-]+", "", s).casefold()

    expected = key(re.split(r"(?i)[ ._-]*(?:S\d{1,3}(?:E\d+|\b)|第\d+[季集期])", title, 1)[0])
    if not expected or expected in {"tv", "shows", "电视剧", "剧集", "未命名任务"}:
        return False
    parts = rel.replace("\\", "/").strip("/").split("/")
    # Only the file and its immediate work directory (optionally above a season)
    # can identify the show. The account name and higher ancestors cannot.
    parts[-1] = re.sub(r"(?i)\.(?:strm|mkv|mp4|avi|mov|m4v|ts|webm|m2ts)$", "", parts[-1])
    folders = parts[:-1]
    if folders and re.fullmatch(r"(?i)(?:season[ ._-]*\d+|S\d+|第\d+季)", folders[-1]):
        folders.pop()
    for segment in [*folders[-1:], parts[-1]]:
        stem = re.split(r"(?i)[ ._-]*(?:S\d{1,3}(?:E|\b)|EP?\d+|第\d+[季集期]|\(\d{4}\)|\{tmdb)", segment, 1)[0]
        if key(stem) == expected:
            return True
    return False


def _extract_episodes_from_manifest_rels(rels: Sequence[str], *, season: int, task: Task) -> set[int]:
    from app.extensions.runtime.drama_orchestrator.season_subdir import explicit_season, season_dir_number
    from app.services.library_episode_dedup import _is_excluded_library_path

    confirmed: set[int] = set()
    for raw_rel in rels:
        rel_norm = str(raw_rel or "").replace("\\", "/").lstrip("/")
        if not rel_norm or _is_excluded_library_path(rel_norm) or not matches_library_work(task, rel_norm):
            continue
        fname = posixpath.basename(rel_norm)
        if not fname or is_sample_filename(fname):
            continue
        parent = posixpath.dirname(rel_norm)
        parsed = extract_progress_entry_from_file(filename=fname, full_path=parent, default_season=int(season))
        if not parsed or parsed.get("content_variant") != MAIN_CONTENT_VARIANT:
            continue
        eff_sn = explicit_season(fname)
        if eff_sn is None:
            eff_sn = season_dir_number(parent)
        if eff_sn is None:
            eff_sn = explicit_season(parent)
        if eff_sn is None:
            eff_sn = int(season)
        if int(eff_sn) != int(season):
            continue
        ep_start = _pos_int(parsed.get("episode"))
        if ep_start is None:
            continue
        ep_end = _pos_int(parsed.get("episode_end")) or ep_start
        for ep_num in range(ep_start, min(ep_end, ep_start + 4) + 1):
            confirmed.add(ep_num)
    return confirmed


def _verified_scrapes(db, tmdb_ids, accounts, meta):
    """The manifest owns the output path. Only the current account's physical file can back it."""
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
    from app.services.canonical_episode_slot import anchored
    from app.services.dl302_strm_parts.manifest_store import compute_rel_path_hash
    from app.services.media_lineage.store import _strm_path
    from app.services.media_parser import is_video_filename

    by_id = {a.id: a for a in accounts if a.enabled}
    if not tmdb_ids or not by_id:
        return {}
    item, manifest = StrmScrapeItem, StrmManifestEntry
    rows = db.execute(select(item.tmdb_id, item.season, item.episode, item.rel_path, item.source_fid).where(
        item.status == "scraped", item.media_type == "tv", item.tmdb_id.in_(tmdb_ids),
        item.season > 0, item.episode > 0, item.source_fid.is_not(None)))
    candidates = {}
    for tmdb, sn, ep, path, fid in rows:
        rel = path.replace("\\", "/").lstrip("/")
        if rel and fid:
            candidates[rel, fid] = tmdb, sn, ep
    verified = {}
    keys = list(candidates)
    rel_expr = effective_manifest_rel_path(manifest)
    for offset in range(0, len(keys), 200):
        chunk = keys[offset:offset + 200]
        paths = {p for rel, _ in chunk for p in (rel, "/" + rel)}
        hashes = {compute_rel_path_hash(p) for p in paths}
        owners = select(manifest.account_id, rel_expr).where(
            manifest.account_id.in_(by_id), or_(manifest.rel_path_hash.in_(hashes), rel_expr.in_(paths)))
        if meta.get("active_root_mode"):
            root, mode = meta["active_root_mode"]
            owners = owners.where(manifest.root_key == root, manifest.mode == mode)
        outputs = {(aid, path.replace("\\", "/").lstrip("/")) for aid, path in db.execute(owners)}
        files = select(Cache.account_id, Cache.fid, Cache.full_path).where(
            Cache.account_id.in_(by_id), Cache.fid.in_([fid for _, fid in chunk]), Cache.is_dir.is_(False))
        for aid, fid, full in db.execute(files):
            if not anchored(aid, fid) or not is_video_filename(full):
                continue
            account = by_id[aid]
            mapped = _strm_path(account, meta["config"], full)
            plain = posixpath.splitext(full.lstrip("/"))[0] + ".strm"
            for rel in ([mapped] if mapped else [plain, f"{account.name}/{plain}"]):
                if (aid, rel) in outputs and (rel, fid) in candidates:
                    tmdb, sn, ep = candidates[rel, fid]
                    verified.setdefault((aid, tmdb), set()).add((sn, ep))
    return verified


def build_gap_fill_batch_context(db: Session, tasks: Sequence[Task]) -> GapFillBatchContext:
    """为批量进度页一次性预取账号/V2 槽位/刮削/STRM 清单（固定 O(1) 索引查询，杜绝 N×全表扫）。"""
    all_accs = list(db.execute(select(DriveAccount)).scalars().all())
    accounts_by_name = {str(a.name).strip(): a for a in all_accs if getattr(a, "name", None)}
    task_ids = [int(t.id) for t in tasks if _pos_int(getattr(t, "id", None)) is not None]
    v2_slots_by_task: dict[int, list[Any]] = {}
    if task_ids:
        v2_slots_by_task = query_slots(db, task_ids)
        filter_sources(db, list(tasks), v2_slots_by_task, {})

    tmdb_ids = sorted({_pos_int(getattr(t, "tmdb_id", None)) for t in tasks if _pos_int(getattr(t, "tmdb_id", None)) is not None})
    strm_meta = _load_strm_meta(db)
    task_prefix_specs: list[tuple[int, int, tuple[str, ...]]] = []
    acc_ids_needed: set[int] = set()
    all_prefixes: list[str] = []
    for t in tasks:
        tid = _pos_int(getattr(t, "id", None))
        if tid is None:
            continue
        acc = accounts_by_name.get(str(getattr(t, "account_name", "") or "").strip())
        if acc is None or not bool(getattr(acc, "enabled", False)):
            continue
        prefixes = _build_task_strm_prefixes(acc, str(getattr(t, "savepath", "") or ""), strm_meta)
        if not prefixes:
            continue
        acc_ids_needed.add(int(acc.id))
        task_prefix_specs.append((tid, int(acc.id), tuple(prefixes)))
        all_prefixes.extend(prefixes)

    manifest_rels_by_task: dict[int, list[str]] = {}
    verified_manifest_rels = {}
    by_id = {t.id: t for t in tasks}
    if task_prefix_specs and acc_ids_needed:
        root_modes = _resolve_manifest_root_modes(db, list(acc_ids_needed), strm_meta.get("active_root_mode"))
        fetched = _fetch_manifest_rels_by_prefixes(db, root_modes=root_modes, account_ids=list(acc_ids_needed), prefixes=all_prefixes)
        for tid, aid, pref_tuple in task_prefix_specs:
            slash_prefs = tuple(f"{p}/" for p in pref_tuple)
            matched = [
                rel for row_aid, rel in fetched
                if (row_aid is None or row_aid == aid) and rel.startswith(slash_prefs)
            ]
            if matched:
                manifest_rels_by_task[tid] = matched
                verified_manifest_rels[tid] = [
                    rel for row_aid, rel in fetched if row_aid == aid and rel.startswith(slash_prefs)
                    and matches_library_work(by_id[tid], rel, require_tmdb=True)
                ]

    return GapFillBatchContext(
        accounts_by_name=accounts_by_name,
        v2_slots_by_task=v2_slots_by_task,
        scraped_by_work=_verified_scrapes(db, tmdb_ids, all_accs, strm_meta),
        manifest_rels_by_task=manifest_rels_by_task,
        verified_manifest_rels=verified_manifest_rels,
    )


def query_strm_scraped_confirmed_episodes(
    db: Session,
    task: Task,
    *,
    season: int,
    batch_context: GapFillBatchContext | None = None,
) -> set[int]:
    """查询 STRM 刮削台账中已确认刮削（且未被清单剔除）的真实媒体库集号（索引精查，零全表扫）。"""
    tmdb_id = _pos_int(getattr(task, "tmdb_id", None))
    if tmdb_id is None or season <= 0:
        return set()
    name = str(getattr(task, "account_name", "") or "").strip()
    if batch_context is None:
        account = db.scalar(select(DriveAccount).where(DriveAccount.name == name, DriveAccount.enabled.is_(True)))
        if not account:
            return set()
        by_work = _verified_scrapes(db, [tmdb_id], [account], _load_strm_meta(db))
    else:
        account = batch_context.accounts_by_name.get(name)
        by_work = batch_context.scraped_by_work
    if not account or not account.enabled:
        return set()
    return {ep for sn, ep in by_work.get((account.id, tmdb_id), ()) if sn == season}


def query_strm_manifest_confirmed_episodes(
    db: Session,
    task: Task,
    *,
    season: int,
    batch_context: GapFillBatchContext | None = None,
) -> set[int]:
    """Display hints only. May include title matches without a verified work identifier."""
    task_id = _pos_int(getattr(task, "id", None))
    if task_id is None or season <= 0:
        return set()
    if batch_context is not None:
        return _extract_episodes_from_manifest_rels(batch_context.manifest_rels_by_task.get(task_id, ()), season=season, task=task)

    acc_name = str(getattr(task, "account_name", "") or "").strip()
    if not acc_name:
        return set()
    acc = db.scalar(select(DriveAccount).where(DriveAccount.name == acc_name, DriveAccount.enabled.is_(True)).limit(1))
    if acc is None:
        return set()
    strm_meta = _load_strm_meta(db)
    prefixes = _build_task_strm_prefixes(acc, str(getattr(task, "savepath", "") or ""), strm_meta)
    if not prefixes:
        return set()
    root_modes = _resolve_manifest_root_modes(db, [int(acc.id)], strm_meta.get("active_root_mode"))
    fetched = _fetch_manifest_rels_by_prefixes(db, root_modes=root_modes, account_ids=[int(acc.id)], prefixes=prefixes)
    slash_prefs = tuple(f"{p}/" for p in prefixes)
    matched = [rel for row_aid, rel in fetched if (row_aid is None or row_aid == int(acc.id)) and rel.startswith(slash_prefs)]
    return _extract_episodes_from_manifest_rels(matched, season=season, task=task)


__all__ = [
    "GapFillBatchContext",
    "build_gap_fill_batch_context",
    "query_strm_manifest_confirmed_episodes",
    "query_strm_scraped_confirmed_episodes",
]
