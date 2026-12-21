"""Bounded pagination shared by drive adapters."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

if TYPE_CHECKING:
    from .base_adapter import BaseCloudDriveAdapter

PageFetch = Callable[[int, int], tuple[list[Any], Optional[int], Optional[bool]]]
CursorFetch = Callable[[str, int], tuple[list[Any], Optional[str], Optional[int], Optional[bool]]]
Converter = Callable[[Any], Optional[dict[str, Any]]]
FidGetter = Callable[[dict[str, Any]], str]


def truncated_listing() -> dict[str, Any]:
    return {"code": 1, "truncated": True, "message": "目录分页无进展，拒绝返回不完整列表", "data": {"list": []}}


def stalled_page(added: int, *, continued: bool, cursor="", seen=()) -> bool:
    """A requested continuation cannot prove completion with zero new records."""
    return bool(cursor and cursor in seen) or (not added and bool(continued or cursor))


def row_fid(row: dict[str, Any]) -> str:
    return str(row.get("fid") or "")


def _collect_page_rows(
    raw_items: Sequence[Any],
    *,
    convert_item: Converter,
    fid_getter: FidGetter,
    seen_fids: set[str],
    merged: list[dict[str, Any]],
    max_items: int,
) -> tuple[int, int]:
    added_in_page = 0
    filtered_in_page = 0
    for item in raw_items:
        row = convert_item(item)
        if row is None:
            filtered_in_page += 1
            continue
        fid_key = str(fid_getter(row) or "")
        if fid_key and fid_key in seen_fids:
            continue
        if fid_key:
            seen_fids.add(fid_key)
        merged.append(row)
        added_in_page += 1
        if max_items > 0 and len(merged) >= max_items:
            break
    return added_in_page, filtered_in_page


def _verify_terminal(incomplete: bool, info: dict | None = None) -> None:
    if not incomplete:
        return
    if info is not None:
        info["has_more"] = True
        return
    from .base_adapter import PaginationLimitError
    raise PaginationLimitError("incomplete directory pagination", reason="pagination_incomplete", code=1)


def _paginate_by_page(
    adapter: BaseCloudDriveAdapter,
    fetch_page: PageFetch,
    *,
    convert_item: Converter,
    fid_getter: FidGetter = row_fid,
    page_size: int = 100,
    start_page: int = 1,
    max_pages: int = 500,
    max_items: int = 0,
    drive_label: str = "",
    strict: bool = True,
    on_after_page: Optional[Callable[[], None]] = None,
) -> list[dict[str, Any]]:
    """API-4: 页码派通用分页器（内置 seen_fids / added_in_page==0 / 满页 Fail-Closed）。"""
    expected, promised, filtered_count = 0, False, 0
    merged: list[dict[str, Any]] = []
    seen_fids: set[str] = set()
    eff_max_pages = max(1, int(max_pages))
    eff_size = max(1, int(page_size))
    label = drive_label or str(getattr(adapter, "DRIVE_NAME", "") or getattr(adapter, "DRIVE_TYPE", ""))
    page_info = None
    for idx in range(eff_max_pages):
        page = start_page + idx
        raw_items, total_hint, has_more = fetch_page(page, eff_size)
        expected = max(expected, int(total_hint or 0))
        if not raw_items:
            _verify_terminal(strict and bool(promised or has_more or expected > len(merged) + filtered_count), page_info)
            break
        promised = bool(has_more)
        added, filtered = adapter._collect_page_rows(
            raw_items,
            convert_item=convert_item,
            fid_getter=fid_getter,
            seen_fids=seen_fids,
            merged=merged,
            max_items=max_items,
        )
        if max_items > 0 and len(merged) >= max_items:
            return merged[:max_items]
        filtered_count += filtered
        if added == 0 and filtered == 0:
            _verify_terminal(strict, page_info)
            break
        if has_more is False:
            break
        if total_hint is not None and total_hint > 0 and len(merged) >= total_hint:
            break
        if has_more is None and (total_hint is None or total_hint <= 0) and len(raw_items) < eff_size:
            break
        if idx + 1 >= eff_max_pages:
            from .base_adapter import PaginationLimitError

            raise PaginationLimitError(
                f"{label}目录分页达到上限({eff_max_pages}页)仍有余量，拒绝返回截断列表",
                reason="pagination_limit_exceeded",
                code=1,
            )
        if on_after_page is not None:
            on_after_page()
    _verify_terminal(strict and bool(promised or expected > len(merged) + filtered_count), page_info)
    return merged[:max_items] if max_items > 0 else merged


def _paginate_by_offset(
    adapter: BaseCloudDriveAdapter,
    fetch_page: PageFetch,
    *,
    convert_item: Converter,
    fid_getter: FidGetter = row_fid,
    limit: int = 1000,
    start_offset: int = 0,
    page_info: dict | None = None,
    max_pages: int = 500,
    max_items: int = 0,
    drive_label: str = "",
    strict: bool = True,
) -> list[dict[str, Any]]:
    """API-4: offset 派通用分页器（内置 seen_fids / added_in_page==0 / 满页 Fail-Closed）。"""
    expected, promised, filtered_count = 0, False, 0
    merged: list[dict[str, Any]] = []
    seen_fids: set[str] = set()
    offset = max(0, int(start_offset))
    eff_limit = max(1, int(limit))
    eff_max_pages = max(1, int(max_pages))
    label = drive_label or str(getattr(adapter, "DRIVE_NAME", "") or getattr(adapter, "DRIVE_TYPE", ""))
    for idx in range(eff_max_pages):
        raw_items, total_hint, has_more = fetch_page(offset, eff_limit)
        if page_info is not None:
            # An empty or duplicate page cannot retract a previously declared total.
            page_info["total"] = max(page_info.get("total", 0), total_hint or 0)
            # With no total, an empty follow-up cannot prove the promised rows were listed.
            unexpected_empty = not raw_items and not page_info["total"] and page_info.get("has_more")
            page_info["has_more"] = bool(has_more or unexpected_empty)
        expected = max(expected, int(total_hint or 0))
        if not raw_items:
            _verify_terminal(strict and bool(promised or has_more or expected > len(merged) + filtered_count), page_info)
            break
        promised = bool(has_more)
        added, filtered = adapter._collect_page_rows(
            raw_items,
            convert_item=convert_item,
            fid_getter=fid_getter,
            seen_fids=seen_fids,
            merged=merged,
            max_items=max_items,
        )
        if max_items > 0 and len(merged) >= max_items:
            return merged[:max_items]
        filtered_count += filtered
        if added == 0 and filtered == 0:
            _verify_terminal(strict, page_info)
            break
        offset += len(raw_items)
        if has_more is False:
            break
        if total_hint is not None and total_hint > 0 and len(merged) >= total_hint:
            break
        if has_more is None and len(raw_items) < eff_limit and (total_hint is None or total_hint <= 0 or offset >= total_hint):
            break
        if idx + 1 >= eff_max_pages:
            from .base_adapter import PaginationLimitError

            raise PaginationLimitError(
                f"{label}目录分页达到上限({eff_max_pages}页)仍有余量，拒绝返回截断列表",
                reason="pagination_limit_exceeded",
                code=1,
            )
    _verify_terminal(strict and bool(promised or expected > len(merged) + filtered_count), page_info)
    return merged[:max_items] if max_items > 0 else merged


def _paginate_by_cursor(
    adapter: BaseCloudDriveAdapter,
    fetch_page: CursorFetch,
    *,
    convert_item: Converter,
    fid_getter: FidGetter = row_fid,
    initial_cursor: str = "",
    end_cursors: Sequence[str] = ("", "-1"),
    allow_repeat_cursor: bool = False,
    max_pages: int = 1000,
    max_items: int = 0,
    drive_label: str = "",
    strict: bool = True,
) -> list[dict[str, Any]]:
    """API-4: 游标派通用分页器（内置 seen_fids / seen_cursors / added_in_page==0 / 满页 Fail-Closed）。"""
    expected, promised, filtered_count = 0, False, 0
    merged: list[dict[str, Any]] = []
    seen_fids: set[str] = set()
    seen_cursors: set[str] = set()
    end_set = set(str(c) for c in end_cursors)
    cursor = str(initial_cursor)
    eff_max_pages = max(1, int(max_pages))
    label = drive_label or str(getattr(adapter, "DRIVE_NAME", "") or getattr(adapter, "DRIVE_TYPE", ""))
    page_info = None
    for page_idx in range(1, eff_max_pages + 1):
        if cursor and not allow_repeat_cursor:
            seen_cursors.add(cursor)
        raw_items, next_cursor, total_hint, has_more = fetch_page(cursor, page_idx)
        expected = max(expected, int(total_hint or 0))
        if not raw_items:
            _verify_terminal(strict and bool(promised or has_more or expected > len(merged) + filtered_count), page_info)
            break
        promised = bool(has_more)
        added, filtered = adapter._collect_page_rows(
            raw_items,
            convert_item=convert_item,
            fid_getter=fid_getter,
            seen_fids=seen_fids,
            merged=merged,
            max_items=max_items,
        )
        if max_items > 0 and len(merged) >= max_items:
            return merged[:max_items]
        filtered_count += filtered
        if added == 0 and filtered == 0:
            _verify_terminal(strict and (promised or bool(expected) or not allow_repeat_cursor), page_info)
            break
        if has_more is False:
            break
        next_str = "" if next_cursor is None else str(next_cursor).strip()
        if next_str in end_set:
            if next_str == "-1" or has_more is not True:
                break
        if not next_str and total_hint is not None and total_hint > 0 and len(merged) >= total_hint:
            break
        if next_str and not allow_repeat_cursor and next_str in seen_cursors:
            _verify_terminal(strict)
            break
        if page_idx >= eff_max_pages:
            from .base_adapter import PaginationLimitError

            raise PaginationLimitError(
                f"{label}目录分页达到上限({eff_max_pages}页)仍有余量，拒绝返回截断列表",
                reason="pagination_limit_exceeded",
                code=500,
            )
        cursor = next_str
    _verify_terminal(strict and bool(promised or expected > len(merged) + filtered_count), page_info)
    return merged[:max_items] if max_items > 0 else merged
