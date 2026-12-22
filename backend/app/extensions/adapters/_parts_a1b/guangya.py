"""光鸭目录与分享共用的原始分页校验。"""
from ..base_adapter import PaginationLimitError
from ..guangya_protocol import _deep_get, _extract_data, _extract_items_strict, _to_bool


def incomplete():
    raise PaginationLimitError("光鸭文件清单不完整，请稍后重试", reason="pagination_incomplete")


def _is_exhausted_offset_cursor(cursor, total, access_token):
    if not access_token or total is None or cursor is None or isinstance(cursor, bool):
        return False
    numeric = isinstance(cursor, int) or (isinstance(cursor, str) and cursor.isdigit())
    return numeric and int(cursor) >= total


def parse(adapter, payload):
    adapter._raise_if_failed(payload, "无法获取光鸭文件清单")
    data = _extract_data(payload)
    keys = ("list", "items", "records", "rows", "fileList", "file_list", "files", "resList", "res_list")
    raw = data if isinstance(data, list) else _deep_get(data, *keys)
    if raw is None:
        raw = _deep_get(payload, *keys)
    batch = _extract_items_strict(payload)
    if isinstance(raw, list) and len(batch) != len(raw):
        incomplete()
    for row in batch:
        if not adapter._pick_item_id(row) or not adapter._pick_name(row):
            incomplete()

    def field(*names):
        value = _deep_get(data, *names)
        return _deep_get(payload, *names) if value is None else value

    total = field("total", "totalCount", "count")
    more = field("hasMore", "hasNext", "more", "has_more")
    cursor = field("nextCursor", "next_cursor", "cursor")
    if total is not None and not str(total).isdigit():
        incomplete()
    if not batch and (_to_bool(more) or int(total or 0) > 0):
        incomplete()
    if field("truncated"):
        incomplete()
    return batch, int(total) if total is not None else None, _to_bool(more) if more is not None else None, cursor


def collect(adapter, parent, *, limit=0, access_token=None):
    rows, seen, cursors = [], set(), set()
    cursor = total = None
    size = 100 if access_token else 50
    for page in range(200 if access_token else 500):
        params = dict(parent_id=parent, page=page, page_size=size)
        if access_token:
            result = adapter._client.share_files_list(access_token, cursor=cursor, **params)
        else:
            result = adapter._client.fs_files(**params)
        batch, hint, more, cursor = parse(adapter, result)
        if hint is not None:
            if total is not None and total != hint:
                incomplete()
            total = hint
        before = len(rows)
        for row in batch:
            fid = adapter._pick_item_id(row)
            if fid in seen:
                continue
            seen.add(fid)
            rows.append(row)
        if batch and before == len(rows):
            incomplete()
        if total is not None and (len(rows) > total or more is False and len(rows) < total):
            incomplete()
        complete = total == len(rows)
        if cursor == "" or (cursor in (0, "0") and not (access_token and complete)):
            cursor = None
        # 分享清单末页仍会返回下一页的起始位置，只有收齐全部条目时才能忽略它。
        if complete:
            if more is True or (cursor is not None and not _is_exhausted_offset_cursor(cursor, total, access_token)):
                incomplete()
        elif cursor:
            if not batch or cursor in cursors or more is False:
                incomplete()
            cursors.add(cursor)
        if limit and len(rows) >= limit:
            return rows[:limit]
        if more is False or complete:
            return rows
        if (page == 0 or batch) and not cursor and more is None and total is None and len(batch) < size:
            return rows
        if not batch:
            incomplete()
    incomplete()
