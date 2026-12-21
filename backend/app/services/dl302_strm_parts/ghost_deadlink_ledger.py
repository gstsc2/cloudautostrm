"""Passive playback evidence and local-only, identity-checked STRM maintenance."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import load_only

from app.core.net_safety import is_path_within, validate_strm_root_path
from app.core.playback_contract import DL2_SUPPORTED, Dl2InvalidPathError, normalize_dl2_path
from app.core.settings import settings
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.models.strm_manifest_entry import StrmManifestEntry
from app.services import dl302_strm as strm
from app.services.dl302_settings import extract_strm_preserve_scan_root
from app.services.dl302_strm_parts import manifest_store
from app.services.dl302_strm_parts.streaming_writer import scope_scan_output

logger = logging.getLogger(__name__)
_LOCK = threading.RLock()
_LIMIT = 2000
_TRANSIENT = (
    "timeout", "timed_out", "rate_limit", "429", "too_many", "401", "403", "auth", "token",
    "500", "502", "503", "504", "circuit", "ssrf", "client_abort", "canceled", "cancelled",
    "sub_pool_empty", "negative_cache", "forbidden", "permission", "throttl",
)
_MISSING = re.compile(r"not_found|(?<![0-9])404(?![0-9])|target_missing|no_such_file")
_ROUTE = re.compile(r"^/(?:dl2?|revproxy)/([^/]+)/(.+)$")


def _path() -> Path:
    return Path(settings.resolved_app_data_dir) / "strm_ghost_deadlinks.json"


def _read() -> dict[str, dict]:
    path = _path()
    if path.is_symlink():
        raise ValueError("unsafe ledger path")
    if not path.exists():
        return {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, dict):
        raise ValueError("invalid STRM ledger")
    return rows


def _save(rows: dict[str, dict]) -> None:
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    if len(rows) > _LIMIT:
        newest = sorted(rows, key=lambda k: rows[k]["last_seen_at"], reverse=True)[:_LIMIT]
        rows = {k: rows[k] for k in newest}
    tmp = path.with_name(f".strmtmp.{secrets.token_hex(6)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)  # media-fs-perm: allowed-private-data
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            json.dump(rows, out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _identity(drive: str, path: str) -> tuple[str, str] | None:
    key = str(drive or "").strip().lower()
    if key == "115" or key not in DL2_SUPPORTED:
        return None
    try:
        rel = normalize_dl2_path(path)
    except Dl2InvalidPathError:
        logger.debug("Ignoring invalid STRM playback path")
        return None
    if len(rel) > 4096 or any(c in rel for c in "\x00\r\n?#"):
        return None
    return key, rel


def _evidence(*, drive_key="", rel_path="", route="", status_code=0, cache_hit=False,
              error_reason="", outcome="") -> tuple[str, str, bool] | None:
    code = int(status_code or 0)
    if code == 404 and not cache_hit:
        reason = re.sub(r"[\s-]+", "_", f"{error_reason} {outcome}".lower())
        if any(t in reason for t in _TRANSIENT) or not _MISSING.search(reason):
            return None
    elif code not in (200, 206, 302):
        return None
    raw = str(rel_path or "").split("?", 1)[0].split("#", 1)[0]
    if route:
        parts = str(route).split("?", 1)[0].strip("/").split("/", 2)
        if len(parts) >= 2 and parts[0] in {"dl", "dl2", "revproxy"}:
            drive_key = parts[1]
            if len(parts) == 3 and not raw:
                raw = parts[2]
            prefix = f"/{parts[0]}/{drive_key}/"
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
    ident = _identity(drive_key, raw)
    return (*ident, code == 404) if ident else None


def record_passive_playback_outcome(*, now: float | None = None, min_window_gap_sec: int = 300,
                                    session_bind=None, **event) -> None:
    record_playback_batch([event], session_bind=session_bind, now=now, min_window_gap_sec=min_window_gap_sec)


def record_playback_batch(events, *, session_bind=None, now=None, min_window_gap_sec=300) -> None:
    """One atomic rewrite per committed batch. Only confirmations need a read session."""
    evidence = [ev for item in events if (ev := _evidence(**item))]
    if not evidence:
        return
    stamp = time.time() if now is None else float(now)
    with _LOCK:
        rows = _read()
        changed = False
        pending = set()
        confirmed = set()
        for drive, rel, missing in evidence:
            key = hashlib.sha256(f"{drive}\0{rel}".encode()).hexdigest()
            row = rows.get(key)
            if not missing:
                if row:
                    del rows[key]
                    pending.discard(key)
                    confirmed.discard(key)
                    changed = True
                continue
            if not row or stamp - row["first_404_at"] > 7 * 86400:
                rows[key] = dict(entry_key=key, drive_key=drive, rel_path=rel, status="observing",
                                 strike_count=1, first_404_at=stamp, last_404_at=stamp, last_seen_at=stamp)
            elif stamp - row["last_404_at"] >= min_window_gap_sec:
                if row["status"] == "observing":
                    confirmed.add(key)
                row.update(status="confirmed_dead", strike_count=row["strike_count"] + 1,
                           last_404_at=stamp, last_seen_at=stamp)
                pending.add(key)
            elif stamp > row["last_seen_at"]:
                row["last_seen_at"] = stamp
            else:
                continue
            changed = True
        if pending:
            with session_scope(bind=session_bind, auto_commit=False) as db:
                cfg = strm.load_effective_strm_config(db, create_if_missing=False)
                for key in pending:
                    _associate(db, cfg, rows[key])
        if changed:
            _save(rows)
    if confirmed:
        from app.services.workflow_engine import emit_workflow_event
        emit_workflow_event("deadlink_confirmed", {"deadlinks_found": len(confirmed), "issues_count": len(confirmed)},
                            ephemeral=True)


def _linked(p: Path) -> bool:
    return p.is_symlink() or getattr(p, "is_junction", lambda: False)()


def _safe_file(root: Path, rel: str) -> Path | None:
    parts = rel.replace("\\", "/").split("/")
    if any(p in {"", ".", ".."} or ":" in p for p in parts) or _linked(root):
        return None
    target = root
    for part in parts:
        target /= part
        if _linked(target):
            return None
    if not is_path_within(target.resolve(), root.resolve(), strict_child=True) or not target.is_file():
        return None
    return target if target.stat().st_nlink == 1 else None


def _inspect(cfg: dict, row: dict, rel: str) -> tuple[str, Path | None]:
    """Never trust cached ownership, even if the manifest hash appears unchanged."""
    try:
        root = Path(validate_strm_root_path(cfg["strm_root_dir"]))
        target = _safe_file(root, rel)
        if not target or target.suffix.lower() != ".strm":
            return "blocked_path", None
        with target.open("rb") as src:
            data = src.readline(16385)
        line = data.decode("utf-8-sig").strip()
        prefix = cfg.get("strm_prefix_url") or ""
        if len(data) > 16384 or not strm.is_cloudautostrm_owned_strm_url(line, prefix_url=prefix):
            return "blocked_unowned", None
        url, base = urlsplit(line), urlsplit(prefix)
        if url.username is not None or (base.netloc and url.netloc.lower() != base.netloc.lower()):
            return "blocked_unowned", None
        path = url.path
        base_path = base.path.rstrip("/")
        if base_path and path.startswith(base_path + "/"):
            path = path[len(base_path):]
        match = _ROUTE.fullmatch(path)
        if not match or _identity(*match.groups()) != (row["drive_key"], row["rel_path"]):
            return "blocked_mismatch", None
        return "cleanable", target
    except (ValueError, OSError, RuntimeError) as exc:
        logger.debug("STRM ownership check failed: %s", type(exc).__name__)
        return "blocked_path", None


def _projected_hashes(db, cfg, row):
    """Probe the indexed manifest key even for titles with thousands of E01 files."""
    drive_type = DL2_SUPPORTED[row["drive_key"]]
    accounts = db.scalars(select(DriveAccount).options(
        load_only(DriveAccount.name, DriveAccount.config_json)
    ).where(DriveAccount.drive_type == drive_type))
    for account in accounts:
        bases = strm.extract_account_media_base_paths(account)
        subdir = strm.extract_dl302_strm_output_subdir(account)
        preserve = extract_strm_preserve_scan_root(account)
        for base in bases:
            path = row["rel_path"]
            if len(bases) > 1:
                path = strm._to_relative_media_path(path, base)
                if not path:
                    continue
            local = strm._media_path_to_strm_relative_path(strm._normalize_strm_output_relative_path(path))
            rel = scope_scan_output(subdir, base, local, preserve)
            if cfg["strm_mode"] == "independent" and cfg["strm_layout"] != "flat":
                rel = strm._join_relative_output(strm._sanitize_path_segment(account.name), rel)
            safe = "/".join(strm._safe_strm_path_parts(list(PurePosixPath(rel).parts)))
            yield manifest_store.compute_rel_path_hash(safe)


def _associate(db, cfg: dict, row: dict) -> None:
    """Bound candidate reads even for common episode names. Ambiguity blocks removal."""
    root_key = manifest_store.compute_strm_root_key(cfg["strm_root_dir"])
    out = strm._normalize_strm_output_relative_path(row["rel_path"])
    local = strm._media_path_to_strm_relative_path(out)
    name = strm._safe_strm_path_parts([PurePosixPath(local).name])[-1]
    m = StrmManifestEntry
    effective = manifest_store.effective_manifest_rel_path(m)
    stmt = select(effective).where(m.root_key == root_key, m.mode == cfg["strm_mode"])
    hashes = set(_projected_hashes(db, cfg, row))
    if hashes:
        stmt = stmt.where(m.rel_path_hash.in_(hashes))
    else:
        # A retired account may still have a local manifest.
        stmt = stmt.where((effective == name) | effective.endswith("/" + name, autoescape=True))
    candidates = list(db.scalars(stmt.limit(101)))
    row.update(root_key=root_key, mode=cfg["strm_mode"], strm_rel_path=None,
               owned_by_cloudautostrm=False, review_status="not_located")
    if len(candidates) > 100:
        row["review_status"] = "ambiguous"
        return
    checked = [(rel, _inspect(cfg, row, rel)[0]) for rel in candidates]
    matches = [(rel, state) for rel, state in checked if state == "cleanable"]
    if len(matches) == 1 or len(checked) == 1:
        rel, state = (matches or checked)[0]
        row.update(strm_rel_path=rel, owned_by_cloudautostrm=state == "cleanable", review_status=state)
    elif len(checked) > 1:
        row["review_status"] = "ambiguous"


def list_ghost_deadlinks(*, include_observing=False) -> dict[str, Any]:
    with _LOCK:
        rows = sorted(_read().values(), key=lambda r: r["last_seen_at"], reverse=True)
    confirmed = [r for r in rows if r["status"] == "confirmed_dead"]
    for row in rows:
        for field in ("rel_path", "strm_rel_path"):
            if row.get(field):
                row[field] = row[field].split("?", 1)[0]
    return {
        "confirmed_count": len(confirmed),
        "observing_count": len(rows) - len(confirmed),
        "cleanable_owned_count": sum(bool(r.get("owned_by_cloudautostrm")) for r in confirmed),
        "entries": rows if include_observing else confirmed,
    }


def dismiss_ghost_deadlinks(*, entry_keys: list[str]) -> dict[str, int]:
    with _LOCK:
        rows = _read()
        keys = set(entry_keys) & rows.keys()
        if keys:
            for k in keys:
                del rows[k]
            _save(rows)
    return {"dismissed_count": len(keys)}


def _review(db, cfg: dict, row: dict) -> tuple[str, Path | None]:
    rel = row.get("strm_rel_path")
    if not rel:
        return row.get("review_status", "not_located"), None
    if (row.get("root_key") != manifest_store.compute_strm_root_key(cfg["strm_root_dir"])
            or row.get("mode") != cfg["strm_mode"]):
        return "blocked_root_changed", None
    m = StrmManifestEntry
    current = db.scalar(select(manifest_store.effective_manifest_rel_path(m)).where(
        m.root_key == row["root_key"], m.mode == row["mode"],
        m.rel_path_hash == manifest_store.compute_rel_path_hash(rel),
    ))
    if current != rel:
        return "blocked_manifest", None
    return _inspect(cfg, row, rel)


def _cleanup_one(bind, cfg, row, dry_run):
    with session_scope(bind=bind) as db:
        state, target = _review(db, cfg, row)
        if not target or dry_run:
            return state
        root = Path(cfg["strm_root_dir"])
        rel = row["strm_rel_path"]
        # Take the manifest write lock before the last identity check. A failed
        # recheck rolls back the deletion without touching the replacement file.
        removed = manifest_store.delete_manifest_entries(db, root_dir=root, mode=row["mode"], rel_paths=[rel])
        if removed != 1 or _inspect(cfg, row, rel)[1] != target:
            raise OSError("STRM changed during cleanup")
        target.unlink()
        try:
            info = _safe_file(root, str(PurePosixPath(rel).with_name(target.stem + "-mediainfo.json")))
            if info:
                info.unlink()
        except OSError as exc:
            logger.warning("STRM MediaInfo cleanup failed: %s", type(exc).__name__)
            return "deleted_mediainfo_failed"
        return "deleted"


def cleanup_ghost_deadlinks(*, dry_run: bool = True, entry_keys: list[str] | None = None,
                            session_bind=None) -> dict[str, Any]:
    result = dict(dry_run=dry_run, deleted_count=0, cleanable_count=0, blocked_count=0, entries=[])
    selected = None if entry_keys is None else set(entry_keys)
    if selected is not None and not selected:
        return result
    with session_scope(bind=session_bind, auto_commit=False) as db:
        cfg = strm.load_effective_strm_config(db, create_if_missing=False)
    root = Path(cfg["strm_root_dir"])
    lock_key = strm._strm_root_lock_key(str(root))
    if not strm._acquire_strm_root_lock(lock_key):
        return {**result, "ok": False, "reason": "sync_in_progress"}
    try:
        with _LOCK:
            rows = _read()
            for key, row in list(rows.items()):
                if row["status"] != "confirmed_dead" or (selected is not None and key not in selected):
                    continue
                try:
                    state = _cleanup_one(session_bind, cfg, row, dry_run)
                except (OSError, SQLAlchemyError) as exc:
                    logger.warning("STRM cleanup failed: %s", type(exc).__name__)
                    state = "cleanup_failed"
                if state.startswith("deleted"):
                    del rows[key]
                    result["deleted_count"] += 1
                if state == "cleanable" or state.startswith("deleted"):
                    result["cleanable_count"] += 1
                else:
                    result["blocked_count"] += 1
                    row.update(review_status=state, owned_by_cloudautostrm=False)
                result["entries"].append({"entry_key": key, "status": state})
            if not dry_run and result["entries"]:
                _save(rows)
    finally:
        strm._release_strm_root_lock(lock_key, dispatch_pending=False)
    return result
