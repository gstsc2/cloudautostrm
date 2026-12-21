"""Automatic STRM sidecar policy and compatibility with boolean-only settings."""

from contextvars import ContextVar
from typing import Literal, get_args

from app.core.errors import bad_request

StrmSidecarMode = Literal["off", "incremental_subtitle", "manual_full"]
DL302_STRM_SIDECAR_MODE_KEY = "StrmSidecarMode"
DL302_STRM_MIRROR_SIDECARS_KEY = "StrmMirrorSidecars"
DL302_STRM_SIDECAR_CATEGORIES = ("subtitle", "nfo", "artwork")


def parse_strm_sidecar_categories(value: object) -> list[str]:
    if value is None:
        return list(DL302_STRM_SIDECAR_CATEGORIES)
    if isinstance(value, (list, tuple, set)):
        parts = [str(v or "").strip().lower() for v in value]
    else:
        text = str(value or "").strip()
        if not text:
            return list(DL302_STRM_SIDECAR_CATEGORIES)
        parts = [chunk.strip().lower() for chunk in text.replace(";", ",").split(",")]
    picked = {p for p in parts if p in DL302_STRM_SIDECAR_CATEGORIES}
    if not picked:
        return list(DL302_STRM_SIDECAR_CATEGORIES)
    return [c for c in DL302_STRM_SIDECAR_CATEGORIES if c in picked]


def resolve_sidecar_mode(mode: object, legacy: object) -> StrmSidecarMode:
    if mode in get_args(StrmSidecarMode):
        return mode
    return "incremental_subtitle" if str(legacy).strip().lower() in {"true", "1", "yes", "on"} else "off"


def update_sidecar_mode(current: dict[str, str], payload: dict[str, object]) -> None:
    mode = payload.get("strm_sidecar_mode")
    if mode is not None and mode not in get_args(StrmSidecarMode):
        raise bad_request("VALIDATION_ERROR", "不支持的伴随文件镜像模式")
    if "strm_sidecar_mode" in payload or "strm_mirror_sidecars" in payload:
        mode = resolve_sidecar_mode(mode, payload.get("strm_mirror_sidecars"))
        current[DL302_STRM_SIDECAR_MODE_KEY] = mode
    if DL302_STRM_SIDECAR_MODE_KEY in current:
        effective = resolve_sidecar_mode(current[DL302_STRM_SIDECAR_MODE_KEY], current.get(DL302_STRM_MIRROR_SIDECARS_KEY))
        current[DL302_STRM_MIRROR_SIDECARS_KEY] = "false" if effective == "off" else "true"


# The existing collector takes a single output subdirectory per account. Project one
# scan root at a time only during local candidate collection, never during download.
_scan_view: ContextVar[tuple[int, str, str] | None] = ContextVar("sidecar_scan_view", default=None)


def sidecar_scan_view(account):
    view = _scan_view.get()
    return view if view and view[0] == account.id else None


def needs_split_collection(db, account_id):
    from sqlalchemy import select
    from sqlalchemy.orm import load_only
    from app.models.drive_account import DriveAccount
    from app.services.dl302_settings import extract_strm_preserve_scan_root

    stmt = select(DriveAccount).options(load_only(DriveAccount.config_json)).where(DriveAccount.enabled.is_(True))
    if account_id is not None:
        stmt = stmt.where(DriveAccount.id == account_id)
    return any(extract_strm_preserve_scan_root(a) for a in db.scalars(stmt))


def collect_by_scan_root(db, *, account_id, dirty_dirs, max_files, categories, overwrite_existing):
    from app.services import dl302_strm as strm
    from app.services.dl302_settings import extract_strm_preserve_scan_root
    from app.services.dl302_strm_parts import sidecar_mirror as mirror
    from app.services.dl302_strm_parts.streaming_writer import scope_scan_output

    result = dict(candidates=[], candidates_found=0, skipped_existing=0, skipped_no_strm_dir=0, budget_reached=False)
    seen = set()
    for account in strm.list_strm_source_accounts(db):
        if account_id is not None and account.id != account_id:
            continue
        roots = strm.extract_account_media_base_paths(account)
        subdir = strm.extract_dl302_strm_output_subdir(account)
        for base in roots if extract_strm_preserve_scan_root(account) else [None]:
            remaining = max_files - len(seen)
            if remaining <= 0:
                result["budget_reached"] = True
                return result
            view = (account.id, base, scope_scan_output(subdir, base, "", True)) if base else None
            token = _scan_view.set(view)
            try:
                part = mirror._collect_sidecar_candidates(
                    db, account_id=account.id, only_rel_dirs=dirty_dirs, max_files=remaining,
                    max_bytes=mirror.DEFAULT_MAX_SIDECAR_BYTES, require_existing_dir=True,
                    allowed_categories=categories, overwrite_existing=overwrite_existing,
                )
            finally:
                _scan_view.reset(token)
            if part["error"]:
                raise ValueError(part["error"])
            for key in ("candidates_found", "skipped_existing", "skipped_no_strm_dir"):
                result[key] += part[key]
            result["budget_reached"] |= part["budget_reached"]
            for candidate in part["candidates"]:
                if candidate.safe_rel in seen:
                    continue
                seen.add(candidate.safe_rel)
                if base and len(roots) > 1:
                    candidate.url_path = strm._normalize_relative_media_path(base.rstrip("/") + "/" + candidate.url_path.lstrip("/"))
                result["candidates"].append(candidate)
    return result
