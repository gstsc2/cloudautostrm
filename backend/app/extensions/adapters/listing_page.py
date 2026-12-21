"""可持久化的目录单页接口。仅 terminal 且无截断、无错误时可认定本目录结束。

游标为不透明字符串，包含原生游标、下一页序号、已读数量和页长。
调用者应与本页数据一起提交游标，按目录去重，并为跨页循环设置总预算。
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging

from ._parts_a1b.ownership import valid_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ListingPage:
    items: list[dict]
    next_cursor: str | None
    terminal: bool
    truncated: bool
    total_hint: int | None = None
    raw_code: int = 0


def failed_page(code=1) -> ListingPage:
    try:
        code = int(code or 1)
    except (TypeError, ValueError, OverflowError):
        code = 1
    return ListingPage([], None, False, True, raw_code=code or 1)


def make_listing_page(items, next_cursor=None, *, total_hint=None, raw_code=0, truncated=False) -> ListingPage:
    """将一次已归一化的回包转换为标准页，坏页不可用于推进检查点。"""
    if truncated or raw_code not in (0, "0") or not isinstance(items, list):
        return failed_page(raw_code)
    seen = set()
    for item in items:
        if not isinstance(item, dict) or not valid_id(item.get("fid")):
            return failed_page()
        fid = str(item["fid"]).strip()
        if fid in seen or not str(item.get("file_name") or item.get("name") or "").strip():
            return failed_page()
        seen.add(fid)
    if next_cursor is not None and (not items or not isinstance(next_cursor, str) or not next_cursor.strip()):
        return failed_page()
    if total_hint is not None and (type(total_hint) is not int or total_hint < len(items)):
        return failed_page()
    return ListingPage(items, next_cursor, next_cursor is None, False, total_hint)


# 同一实例可能同时处理普通 ls_dir 和单页请求，不能把页状态挂在账号实例上。
_active = ContextVar("active_listing_page", default=None)


def page_request(adapter):
    active = _active.get()
    return active if active is not None and active.adapter is adapter else None


class _Request:
    def __init__(self, adapter, folder, cursor, limit):
        self.adapter = adapter
        self.folder = str(folder)
        self.drive = adapter.DRIVE_TYPE
        self.page, self.offset, self.token, self.total = 1, 0, None, None
        self.previous, self.channel, self.result = None, None, None
        if cursor is not None:
            drive, path, self.channel, self.page, self.offset, self.token, limit, self.total, self.previous = json.loads(cursor)
            if drive != self.drive or path != self.folder or self.page < 2 or self.offset < 1:
                raise ValueError("目录续扫位置不匹配")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 5000):
            raise ValueError("每页条数无效")
        self.limit = limit

    def size(self, default):
        return min(self.limit or default, default)

    def finish(self, items, size, total=None, more=None, *, token=None, channel="", cursor_based=False):
        """页码/偏移量可由位置续扫，原生游标不能猜测或跳过。"""
        if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
            return failed_page()
        if self.channel is not None and self.channel != channel:
            return failed_page()
        if total is not None:
            if not str(total).isascii() or not str(total).isdigit():
                return failed_page()
            total = int(total)
            if self.total is not None and self.total != total:
                return failed_page()
        else:
            total = self.total
        count = self.offset + len(items)
        if total is not None and (count > total or more is not None and more != (count < total)):
            return failed_page()
        if more is None:
            more = count < total if total is not None else len(items) >= size
        if cursor_based and (bool(token) != more or more and token == self.token or self.token and not items):
            return failed_page()
        if token is not None and type(token) not in (str, int):
            return failed_page()
        first = str(items[0].get("fid")) if items else None
        if (self.previous is not None and first == self.previous) or (more and not items):
            return failed_page()
        cursor = None
        if more:
            cursor = json.dumps([self.drive, self.folder, channel, self.page + 1, count,
                                 token, size, total, first], separators=(",", ":"))
        return make_listing_page(items, cursor, total_hint=total)

    def numbered(self, fetch, convert, size, label, *, offset=False):
        size = self.size(size)
        raw, total, more = fetch(self.offset if offset else self.page, size)
        if not total and self.drive in {"quark", "uc", "115"}:
            total = None  # 旧分页回调将未知总量编码为 0
        items = [convert(item) for item in raw]
        self.result = self.finish(items, size, total, more, channel=label)
        return items

    def by_cursor(self, fetch, convert, start, ends, repeat, label):
        raw, token, total, more = fetch(self.token or start, self.page)
        token = None if token in ends else token
        items = [convert(row) for row in raw]
        size = self.adapter.get_effective_page_size(100, max_size=100)
        numbered = repeat and token == "0"
        if not numbered:
            more = bool(token) if more is None else more
        self.result = self.finish(items, size, total or None, more, token=token,
                                  channel=label, cursor_based=not numbered)
        return items


def fetch_listing_page(adapter, pdir_fid: str, cursor: str | None = None, *, page_size: int | None = None) -> ListingPage:
    """一页一次调用。上游失败不退回整目录读取，不生成可继续提交的游标。"""
    from ._parts_a1b.native_pages import FETCHERS

    try:
        if pdir_fid is None or not str(pdir_fid).strip():
            return failed_page()
        req = _Request(adapter, pdir_fid, cursor, page_size)
        if req.drive == "123pan" and not req.folder.isdecimal():
            return failed_page()
        fetch = FETCHERS.get(req.drive)
        if fetch:
            return fetch(adapter, req)
        if req.drive not in {"quark", "uc", "115", "123pan", "cloud189", "aliyun", "openlist"}:
            return failed_page()
        marker = _active.set(req)
        try:
            response = adapter.ls_dir(pdir_fid)
        finally:
            _active.reset(marker)
        if isinstance(response, ListingPage):
            return response
        if response.get("code") not in (0, "0") or response.get("truncated") or req.result is None:
            return failed_page(response.get("error_code") or response.get("code"))
        return req.result
    except Exception as exc:
        logger.warning("网盘单页读取失败（%s）", type(exc).__name__)
        return failed_page(getattr(exc, "status_code", None) or getattr(exc, "code", 1))


def list_directory_page(adapter, directory, cursor=None, limit=None, context=None) -> ListingPage:
    """扫树入口，账号由调用者绑定到对应适配器。"""
    return fetch_listing_page(adapter, directory, cursor, page_size=limit)
