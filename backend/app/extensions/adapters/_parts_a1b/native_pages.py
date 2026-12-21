"""不使用公共页码分页器的网盘，按原生协议拉取单页。"""
from ..listing_page import failed_page
from .baidu import convert, error_code
from .guangya import parse


def baidu(adapter, req):
    size = req.size(1000)
    if not req.folder.startswith("/") and req.folder != "0":
        return failed_page()
    data = adapter._api_list(adapter._resolve_fid_to_path(req.folder), page=req.page, num=size)
    if code := error_code(data):
        return failed_page(code)
    more = data.get("has_more")
    return req.finish([convert(row) for row in data["list"]], size, data.get("total"),
                      None if more is None else bool(int(more)))


def xunlei(adapter, req):
    from ..xunlei_adapter import API_BASE, FILE_LIST_FILTERS

    size = req.size(1000)
    params = dict(filters=FILE_LIST_FILTERS, limit=size, with_audit="true", thumbnail_size="SIZE_SMALL")
    if req.folder not in ("", "0"):
        params["parent_id"] = req.folder
    if req.token:
        params["page_token"] = req.token
    data = adapter._request("GET", f"{API_BASE}/drive/v1/files", params=params)
    if adapter._has_error(data):
        return failed_page(data.get("error_code"))
    hints = PageEvidence()
    hints.cursor_page(data, "next_page_token", data["files"], size)
    if hints.invalid:
        return failed_page()
    token = data.get("next_page_token")
    return req.finish([adapter._convert_xunlei_item(row) for row in data["files"]], size,
                      hints.total, bool(token), token=token, cursor_based=True)


def guangya(adapter, req):
    adapter._ensure_login()
    size = req.size(50)
    payload = adapter._client.fs_files(parent_id=adapter._normalize_root_parent_id(req.folder),
                                       page=req.page - 1, page_size=size)
    rows, total, more, cursor = parse(adapter, payload)
    if cursor and more is False:
        return failed_page()
    return req.finish([adapter._directory_item(row) for row in rows], size, total, True if cursor else more)


def mobile_identity(row):
    kind = next((str(row[k]).strip().lower() for k in ("fileType", "category", "type")
                 if row.get(k) is not None and not isinstance(row[k], bool) and str(row[k]).strip()), "")
    flag = str(row.get("isFolder", "")).strip().lower()
    folder_id = str(row.get("folderId") or "").strip()
    folder = (flag in {"1", "true", "yes"} or kind in {"folder", "dir", "directory", "d"}
              or (kind.isdecimal() and int(kind) == 0)
              or (folder_id not in {"", "0"} and not str(row.get("fileType", "") or "").strip()))
    fid = str(row.get("fileId") or (folder_id if folder else "") or row.get("id") or "")
    unknown = bool(row.get("type_unknown")) or not (folder or kind or flag in {"0", "false", "no"})
    return fid, None if unknown else folder, unknown


def mobile(adapter, req):
    parent = "/" if req.folder in ("", "0", "root") else req.folder
    payload = adapter._list_disk_dir(parent, cursor=req.token)
    if payload.get("success") is False or payload.get("truncated"):
        return failed_page(payload.get("code"))
    rows = payload.get("items", payload.get("fileList"))
    info = payload.get("pageInfo") or {}
    token = payload.get("nextPageCursor") or info.get("nextPageCursor")
    hints = PageEvidence()
    hints.observe(payload, info)
    if not isinstance(rows, list) or hints.invalid or hints.more is not None and hints.more != bool(token):
        return failed_page()
    items = []
    for row in rows:
        fid, folder, unknown = mobile_identity(row)
        digest = row.get("sha256") or ""
        if str(row.get("contentHashAlgorithm") or "SHA256").upper() == "SHA256":
            digest = row.get("contentHash") or row.get("content_hash") or digest
        items.append(dict(fid=fid, type_unknown=unknown,
                          file_name=row.get("name") or row.get("fileName"), dir=folder,
                          content_hash="" if unknown or folder else str(digest).strip().lower(), share_fid_token="",
                          updated_at=adapter._parse_timestamp(row.get("updatedAt") or row.get("updateTime")),
                          size=int(row.get("size") or 0)))
    return req.finish(items, 500, hints.total, bool(token), token=token, cursor_based=True)


FETCHERS = {"baidu": baidu, "xunlei": xunlei, "guangya": guangya, "cloud139": mobile}


class PageEvidence:
    """Keep provider hints across pages, including totals omitted on the last page."""

    def __init__(self):
        self.total = self.more = None
        self.invalid = False
        self.terminal_cursor = False

    def observe(self, *parts):
        self.more = None
        for part in parts:
            if not isinstance(part, dict):
                self.invalid = True
                continue
            if (part.get("success") is False or part.get("ok") is False or part.get("protocol_drift")
                    or any(str(part.get(k) or "").lower() not in ("", "0", "false")
                           for k in ("partial", "truncated", "incomplete", "page_error", "error_code"))):
                self.invalid = True
            for key in ("_total", "total", "total_count", "totalCount"):
                if key not in part:
                    continue
                raw = str(part[key])
                if not raw.isascii() or not raw.isdigit() or len(raw) > 20:
                    self.invalid = True
                    continue
                count = int(raw)
                if self.total is not None and self.total != count:
                    self.invalid = True
                self.total = max(count, self.total or 0)
            for key in ("has_more", "_has_more", "hasMore", "has_next"):
                if key not in part:
                    continue
                raw = str(part[key]).lower()
                more = raw in ("1", "true")
                if (not more and raw not in ("0", "false")) or self.more not in (None, more):
                    self.invalid = True
                self.more = more
        return self.total, self.more

    def cursor_page(self, payload, key, rows, size):
        self.observe(payload, payload.get("metadata", {}))
        token = payload.get(key)
        self.terminal_cursor = key in payload and not token
        if token is not None and (not isinstance(token, str) or token and not token.strip()):
            self.invalid = True
        if self.more is not None and self.more != bool(token):
            self.invalid = True
        if key not in payload and self.total is None and self.more is None and len(rows) >= size:
            self.invalid = True

    def failure(self, result):
        result["truncated"] = True
        if self.total is not None:
            result["metadata"] = {"_total": self.total}
        return result

    def finish(self, items, limit, response=None, *, adapter=None, **meta):
        from ..listing_page import page_request
        if adapter is not None and page_request(adapter):
            return {"code": 0}
        result = response if response is not None else {"code": 0, "message": "success", "data": {}}
        result["data"]["list"] = items
        if self.total is None and self.more is None and not self.terminal_cursor:
            result["completeness_unknown"] = True
        else:
            meta["_total"] = self.total if self.total is not None else len(items)
        result.setdefault("metadata", {}).update(meta)
        if limit > 0:
            result["max_items"] = limit
        mismatch = self.total is not None and self.total != len(items)
        if self.invalid or (limit <= 0 and (mismatch or self.more)):
            result.update(code=1, truncated=True, message="目录分页信息不完整，已停止扫描")
        elif mismatch or self.more:
            result["truncated"] = True
        return result


def task_matches(response, job):
    """Some polling APIs omit the echo. Reject conflicting IDs at any receipt level."""
    data = response.get("data")
    parts = (response, data, data.get("save_as") if isinstance(data, dict) else None)
    return all(str(part[key]) == str(job) for part in parts if isinstance(part, dict)
               for key in ("task_id", "taskId") if key in part)
