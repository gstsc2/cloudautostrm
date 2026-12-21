"""123 云盘的分页、目录编号与逐项转存回执。"""
import json
import random
import time

from ..base_adapter import PaginationLimitError


def number(value):
    text = str(value or "").strip()
    if text.isascii() and text.isdecimal() and len(text) <= 20 and not text.startswith("0"):
        return int(text)
    return None


def page_hints(data):
    raw_total = data.get("total", data.get("Total"))
    total = None
    if raw_total is not None:
        if not str(raw_total).isascii() or not str(raw_total).isdecimal():
            raise PaginationLimitError("网盘返回的文件总数无效", reason="invalid_total")
        total = int(raw_total)
    more = any(str(data.get(key) or "").lower() not in ("", "0", "false") for key in ("has_more", "hasMore", "truncated"))
    return total, more


def received_before(adapter):
    from ..listing_page import page_request
    request = page_request(adapter)
    return request.offset if request else 0


def open_page(data, limit, received, response):
    total, more = page_hints(data)
    outer_total, outer_more = page_hints(response)
    total = max(total or 0, outer_total or 0)
    raw = data.get("lastFileId")
    cursor = number(raw)
    rows = data["fileList"]
    if not cursor:
        missing = raw is None and len(rows) >= limit
        malformed = raw is not None and str(raw) not in ("-1", "0")
        if missing or malformed or more or outer_more or total > received:
            raise PaginationLimitError("网盘未返回下一页的位置，目录不完整", reason="missing_cursor")
    return rows, str(cursor or -1), total, bool(cursor)


def request_failure(response):
    status = getattr(response, "status_code", None) or 500
    result = {"code": status, "http_status": status, "message": "123 云盘请求失败，请稍后重试", "data": None}
    retry = (getattr(response, "headers", None) or {}).get("Retry-After")
    if retry is not None:
        result["retry_after"] = retry
    return result


class TransferError(RuntimeError):
    def __init__(self, response):
        self.result = dict(response)
        super().__init__(response.get("message") or "123 云盘未确认转存成功")


def receipt(response):
    if not isinstance(response, dict) or isinstance(response.get("code"), bool):
        raise ValueError("无法确认转存结果")
    if str(response.get("http_status")) == "429":
        raise TransferError(dict(response, code=429))
    if response.get("code") not in (0, "0"):
        raise TransferError(response)
    data = response.get("data")
    info = data.get("Info") if isinstance(data, dict) else None
    fid = number(info.get("FileId")) if isinstance(info, dict) else None
    if not fid or response.get("success") is False or data.get("Reuse") is False:
        raise ValueError("网盘未确认文件已保存，请核对目标目录")
    return fid


def save_tree(adapter, key, password, item, parent, ancestors):
    fid = number(item.get("file_id"))
    name = item.get("file_name")
    kind = str(item.get("type", 0))
    if not fid or fid in ancestors or kind not in ("0", "1") or not isinstance(name, str) or not name.strip():
        raise ValueError("分享文件信息不完整，已停止转存")
    if kind == "0":
        return receipt(adapter._reuse_file(parent, name, item.get("etag") or "", int(item.get("size") or 0)))
    directory = receipt(adapter._mkdir_under(parent, name))
    for child in adapter._share_list(key, password, fid):
        subitem = dict(file_id=child.get("FileId"), file_name=child.get("FileName"),
                       type=child.get("Type"), etag=child.get("Etag"), size=child.get("Size"))
        save_tree(adapter, key, password, subitem, directory, ancestors | {fid})
    return directory


def save_files(adapter, fids, tokens, destination, key, password, names):
    parent = 0 if str(destination) == "0" else number(destination)
    if parent is None or not fids or len(fids) != len(tokens or []) or (names and len(names) != len(fids)):
        return {"code": 400, "message": "请检查转存目录和选中的文件", "data": None}
    if not adapter._ensure_login():
        return {"code": 401, "message": "请先登录 123 云盘", "data": None}
    saved = []
    try:
        for index, (fid, raw) in enumerate(zip(fids, tokens)):
            try:
                item = json.loads(raw)
                if not isinstance(item, dict) or number(item.setdefault("file_id", fid)) != number(fid):
                    raise ValueError("分享文件编号不一致")
                new_id = save_tree(adapter, key, password, item, parent, set())
                if str(new_id) in saved:
                    raise ValueError("多个转存项目返回了相同的文件编号")
                saved.append(str(new_id))
            except TransferError as exc:
                result = exc.result
                result.update(code=result.get("code") or 500, failed_index=index, message=str(exc))
                return result
            except Exception:
                return {"code": 500, "failed_index": index, "message": "无法确认转存结果，请核对目标目录", "data": None}
            time.sleep(random.uniform(0.05, 0.15))
    finally:
        adapter._invalidate_resolve_dir_cache()
    return {"code": 0, "message": "ok", "data": {"_sync": True, "save_as_top_fids": saved}}
