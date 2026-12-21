"""Fail closed on ambiguous listings. Only the first target page can authorize repair."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import logging
import posixpath
from urllib.parse import unquote

from app.core.errors import ApiError, bad_request
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.thirdparty.openlist_client import OpenListError


@dataclass
class TargetRepair:
    root: str
    created: bool = False

    def strategy_for_run(self, strategy):
        # Never infer removals from a just-rebuilt directory, even if the refreshed
        # listing races a concurrent writer. Restore the configured policy next run.
        if self.created:
            return replace(strategy, one_way_delete_extras=False, delete_source_after_sync=False, overwrite=False)
        return strategy


def checked_path(path: str) -> str:
    raw = str(path or "").strip()
    for value in (raw, unquote(raw)):
        if (not value or value.count("/") != raw.count("/") or "\\" in value or "\x00" in value or value.startswith("//")
                or any(part.strip() in {".", ".."} for part in value.split("/"))):
            raise bad_request("SYNC_ENDPOINT_INVALID", "同步目录路径无效")
    return posixpath.normpath("/" + raw.lstrip("/"))


def _missing(exc: Exception) -> bool:
    if isinstance(exc, ApiError):
        return exc.code == "SYNC_OPENLIST_DIR_NOT_FOUND"
    if not isinstance(exc, OpenListError) or exc.http_status not in (None, 200, 404):
        return False
    code, message = exc.api_code, exc.api_message
    if code is None and exc.http_status == 404 and isinstance(exc.payload, str):
        try:
            data = json.loads(exc.payload)
        except ValueError:
            logging.getLogger(__name__).debug("OpenList HTTP 404 without a JSON directory error")
            return False
        if isinstance(data, dict):
            code, message = data.get("code", 404), data.get("message")
    text = str(message or "").strip().lower()
    return str(code) == "404" and (
        text in {"object not found", "directory not found", "目录不存在"}
        or text.startswith("failed get dir: ") and text.endswith(": object not found")
        and not any(word in text for word in ("mount", "storage", "driver", "timeout"))
    )


def _page(client, path, refresh, page, per_page):
    try:
        response = client.fs_list(path, refresh=refresh, page=page, per_page=per_page)
    except (ApiError, OpenListError) as exc:
        if not _missing(exc):
            raise
        raise bad_request("SYNC_OPENLIST_DIR_NOT_FOUND", f"OpenList 目录不存在: {path}") from exc
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict) or str(response.get("code", 200)) != "200":
        raise OpenListError("OpenList 目录响应异常")
    items = data.get("content", data.get("items"))
    total = data.get("total")
    if total is not None:
        if not str(total).isdigit():
            raise OpenListError("OpenList 目录总数无效")
        total = int(total)
    if items is None and ("content" in data or "items" in data) and total == 0:
        items = []  # Go encodes a nil slice as null even on a successful empty listing.
    if not isinstance(items, list):
        raise OpenListError("OpenList 目录清单缺失")
    if total is not None and len(items) != min(per_page, total - (page - 1) * per_page):
        raise OpenListError("OpenList 目录清单不完整")
    for item in items:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip() or "/" in name or name.strip() != name:
            raise OpenListError("OpenList 目录条目无效")
        checked_path(name)
        kind = item.get("is_dir", item.get("isDir", False))
        if not isinstance(kind, bool) and not (isinstance(kind, int) and kind in (0, 1)):
            raise OpenListError("OpenList 目录条目类型无效")
    return items, total


def read_page(client, path, *, page, per_page, refresh, repair: TargetRepair | None = None, cancel_checker=None):
    try:
        return _page(client, path, refresh, page, per_page)
    except ApiError as exc:
        if not (_missing(exc) and page == 1 and repair and path == checked_path(repair.root)):
            raise
        # Never create a mount, or treat an unavailable mount as an empty target.
        parts = path.strip("/").split("/")
        if len(parts) < 2 or not repair.root.startswith("/"):
            raise

    mount = "/" + parts[0]
    with acquire_account_write(normalize_account_key("openlist"), paths=[mount], owner="sync_task", wait_seconds=120.0):
        _page(client, mount, True, 1, per_page)
        current = mount
        for part in parts[1:]:
            if cancel_checker is not None:
                cancel_checker.raise_if_cancelled()
            current = posixpath.join(current, part)
            if current != path:
                try:
                    _page(client, current, True, 1, per_page)
                    continue
                except ApiError as exc:
                    if not _missing(exc):
                        raise
            response = client.fs_mkdir(current)
            if not isinstance(response, dict) or str(response.get("code")) != "200":
                raise OpenListError("OpenList 目标目录创建失败")
        repair.created = True
        return _page(client, path, True, 1, per_page)


def raise_walk_error(exc):
    raise exc
