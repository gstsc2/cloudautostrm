"""A single link owns the directory budget, including pagination and account retries."""
from __future__ import annotations

from contextvars import ContextVar
from urllib.parse import urlsplit

_active = ContextVar("share_directory_budget", default=None)


class PreviewBudgetExhaustedError(Exception):
    """Local preview limit, independent of upstream availability."""


class DirectoryBudget:
    MAX_REQUESTS = 12
    MAX_DEPTH = 4

    def __init__(self, expired=None):
        self.remaining = self.MAX_REQUESTS
        self.expired = expired
        self.truncated = False
        self.first_request = False

    def charge(self):
        if self.truncated or self.remaining <= 0 or (self.expired and self.expired()):
            self.truncated = True
            raise PreviewBudgetExhaustedError("分享目录预览预算超限")
        self.remaining -= 1

    def token(self, adapter, pwd_id, passcode, drive):
        # 115 and 139 obtain the token from a directory response, not a separate token API.
        if self.truncated or (self.expired and self.expired()):
            self.truncated = True
            raise PreviewBudgetExhaustedError("分享目录预览预算超限")
        if drive not in {"115", "cloud139"}:
            return adapter.get_stoken(pwd_id, passcode)
        self.charge()
        self.first_request = True
        token = _active.set(self)
        try:
            return adapter.get_stoken(pwd_id, passcode)
        finally:
            _active.reset(token)

    def detail(self, adapter, pwd_id, stoken, fid):
        self.charge()
        self.first_request = True
        token = _active.set(self)
        try:
            return adapter.get_detail(pwd_id, stoken, fid)
        finally:
            _active.reset(token)


def count_detail_request(drive, url):
    """Charge paging and HTTP retries only in the calling preview context."""
    budget = _active.get()
    if budget is not None:
        if drive == "115" and urlsplit(url).path.startswith("/s/"):
            return  # HTML session bootstrap, no directory entries.
        if budget.first_request:
            budget.first_request = False  # charged at get_detail, including non-paginated adapters
        else:
            budget.charge()
