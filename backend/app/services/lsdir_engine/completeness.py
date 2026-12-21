"""A max_items=0 directory fetch promises a full, terminal listing."""
from sqlalchemy import or_, select
from app.extensions.runtime.drive_op import ProtocolDriftError
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as File


def _flag(value):
    return str(value or "").strip().lower() not in {"", "false", "0", "none", "[]", "{}"}


def require_complete(listing, *, drive_type="", channel="", max_items=0, require_evidence=False):
    def stop(reason):
        raise ProtocolDriftError(f"ls_dir scan_incomplete: {reason}", drive_type=drive_type,
                                 channel=channel, reason=reason)

    if max_items:
        stop("capped_listing")
    if isinstance(listing, dict):
        if listing.get("protocol_drift"):
            stop("adapter_schema_drift")
        if listing.get("status") not in (None, 200, "200") or listing.get("code") not in (None, 0, "0"):
            raise RuntimeError(f"ls_dir status={listing.get('status')} code={listing.get('code')}")
    if not isinstance(listing, dict) or not isinstance(listing.get("data"), dict):
        stop("missing_data_dict")
    data = listing["data"]
    items = data.get("list")
    if not isinstance(items, list):
        stop("missing_list_payload")
    terminal = False
    for source in (listing, data, *(box[key] for box in (listing, data)
                                   for key in ("pagination", "metadata", "pageInfo") if key in box)):
        if not isinstance(source, dict):
            stop("invalid_pagination")
        if any(_flag(source.get(k)) for k in ("max_items", "capped", "sampled", "early_stopped", "_has_more",
                                               "has_next", "nextPageCursor", "resume_partial", "protocol_drift",
                                               "error_code", "completeness_unknown")):
            stop("pagination_incomplete")
        terminal |= any(source.get(k) in (False, "false", "0") for k in ("has_more", "_has_more", "hasMore", "truncated"))
        terminal |= any(source.get(k) in (True, "true", "1") for k in ("complete", "is_complete", "scan_complete"))
        for key, allowed in (("status", (None, 200, "200")), ("code", (None, 0, "0")),
                             ("errno", (None, 0, "0")), ("errNo", (None, 0, "0"))):
            value = source.get(key)
            if isinstance(value, bool) or value not in allowed:
                stop("provider_error")
        if any(source.get(k) is False for k in ("ok", "success", "state")):
            stop("provider_error")
        error = source.get("error")
        if _flag(error) and str(error).strip().lower() not in {"ok", "success", "null"}:
            stop("provider_error")
        if str(source.get("Next", "")).strip() not in {"", "0", "-1", "None"}:
            stop("pagination_incomplete")
        cursor = source.get("lastFileId")
        if isinstance(cursor, bool) or cursor not in (None, -1, "-1", 0, "0", ""):
            stop("pagination_incomplete")
        if "total_pages" in source:
            try:
                page, pages = source.get("page", 1), source["total_pages"]
                if isinstance(page, bool) or isinstance(pages, bool) or int(page) < int(pages):
                    stop("pagination_incomplete")
            except (ValueError, TypeError, OverflowError):
                stop("invalid_pagination")
        if any(_flag(source.get(k)) for k in (
                "truncated", "is_truncated", "partial", "incomplete", "scan_incomplete", "page_error",
                "page_failed", "failed_pages", "pagination_error", "has_more", "hasMore", "next_marker",
                "next_page_token", "next_cursor", "next_page", "interrupted", "errors",
                "is_partial", "page_interrupted", "pagination_failed", "nextPageToken", "nextMarker")):
            stop("pagination_incomplete")
        if any(k in source and not _flag(source[k]) for k in ("complete", "is_complete", "scan_complete")):
            stop("pagination_incomplete")
        for field in ("_total", "total", "total_count", "count", "totalCount"):
            if field in source and source[field] is not None:
                try:
                    if not str(source[field]).isascii() or not str(source[field]).isdigit():
                        stop("invalid_total")
                    count = int(source[field])
                except (ValueError, TypeError, OverflowError):
                    stop("invalid_total")
                if count != len(items):
                    stop("truncated_listing")
                terminal = True
    if require_evidence and not terminal:
        stop("unknown_completeness")


def _restore_mobile_folders(items):
    from app.extensions.adapters._parts_a1b.native_pages import mobile_identity

    for row in items:
        if isinstance(row, dict) and ("isFolder" in row or "folderId" in row):
            fid, folder, _ = mobile_identity(row)
            if folder:
                row.update(dir=True, fid=row.get("fid") or fid, type_unknown=False)


def scan_listing(adapter, drive_type, parent):
    # These legacy adapters discard their terminal marker after joining the pages.
    # Consume the native page contract instead of treating a bare list as proof.
    if drive_type not in {"cloud139", "cloud189", "189", "openlist"} or not callable(getattr(adapter, "ls_dir_page", None)):
        listing = adapter.ls_dir(parent, max_items=0) or {}
        if drive_type == "cloud139" and isinstance(listing, dict):
            data = listing.get("data")
            if isinstance(data, dict) and isinstance(data.get("list"), list):
                _restore_mobile_folders(data["list"])
        return listing
    rows, cursors = [], set()
    cursor = total = None
    for _ in range(500):
        page = adapter.ls_dir_page(parent, cursor)
        if page.raw_code or page.truncated or not isinstance(page.items, list):
            break
        if page.total_hint is not None:
            if total is not None and page.total_hint != total:
                break
            total = page.total_hint
        if drive_type == "cloud139":
            _restore_mobile_folders(page.items)
        rows.extend(page.items)
        cursor = page.next_cursor
        if page.terminal:
            if cursor is None and (total is None or total == len(rows)):
                return dict(code=0, data={"list": rows}, complete=True)
            break
        if not cursor or cursor in cursors or not page.items:
            break
        cursors.add(cursor)
    return dict(code=1, truncated=True, data={"list": []})


def valid_normalization(raw, normalized, valid_keys):
    from app.services.drive_account_lsdir_cache import _bool_is_dir, _pick_name
    ids = {entry["fid"] for entry in normalized}
    if len(ids) != len(normalized):
        return False
    ignored = 0
    for item in raw:
        if not isinstance(item, dict) or item.get("type_unknown") or not valid_keys(item):
            return False
        if _bool_is_dir(item) and _pick_name(item) in {"_cloudautostrm_play_tmp", ".cloudautostrm_play_tmp"}:
            ignored += 1
    return len(normalized) + ignored == len(raw)


def partial_drop(db, aid, parent, incoming, threshold, parent_path=""):
    # Compare direct children only. Descendants inflate a recursive root by orders of magnitude.
    limit = max(threshold, incoming * 10)
    from app.services.drive_account_lsdir_cache import _normalize_parent_path
    prefix = _normalize_parent_path(parent_path).rstrip("/") + "/"
    direct = File.full_path.startswith(prefix, autoescape=True) & ~File.full_path.like(
        prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%/%", escape="!")
    match = or_(File.parent_fid == str(parent), direct) if parent else direct
    present = db.scalar(select(File.id).where(File.account_id == aid, match)
                        .offset(limit - 1).limit(1)) is not None
    return present, limit if present else 0
