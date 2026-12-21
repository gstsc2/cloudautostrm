"""阿里批量接口必须逐项按请求编号确认，不能依赖回包顺序。"""
from .ownership import valid_id, validate_receipt


def receipts(requests, data, *, copy=False):
    replies = data.get("responses")
    if not requests or not isinstance(replies, list) or len(replies) != len(requests):
        raise ValueError("阿里云盘返回的处理结果不完整")
    pending = {str(item["id"]) for item in requests}
    results = {}
    for reply in replies:
        key = str(reply.get("id") or "")
        body = reply.get("body", {})
        if (not valid_id(key) or key not in pending or str(reply.get("status")) not in {"200", "201", "204"}
                or not isinstance(body, dict) or body.get("code") not in (0, "0", None, "")
                or body.get("success") is False or body.get("async_task_id")):
            raise ValueError("阿里云盘未确认全部文件处理成功")
        pending.remove(key)
        results[key] = body.get("file_id")
    if copy:
        ids = validate_receipt([results[str(item["id"])] for item in requests], sources=results)
        if not all(ids):
            raise ValueError("阿里云盘未返回转存后的文件编号")
        return ids


def find_child(adapter, url, drive, parent, name, kind):
    body = dict(drive_id=drive, parent_file_id=parent, limit=100)
    from .native_pages import PageEvidence
    hints = PageEvidence()
    received = 0
    markers = set()
    match = None
    for _ in range(500):
        data = adapter._check_response(adapter._request("POST", url, body=body))
        items = data.get("items")
        if data.get("code") or not isinstance(items, list):
            break
        hints.cursor_page(data, "next_marker", items, body["limit"])
        received += len(items)
        if hints.invalid:
            break
        for item in items:
            if item.get("name") != name or kind and item.get("type") != kind:
                continue
            if (match is not None or not valid_id(item.get("file_id"))
                    or item.get("parent_file_id", parent) != parent):
                raise ValueError("阿里云盘中有重名文件或缺失文件编号，无法确认路径")
            match = item
        marker = data.get("next_marker")
        if not marker:
            if hints.total is not None and hints.total != received:
                break
            return match
        if not items or marker in markers:
            break
        markers.add(marker)
        body = dict(body, marker=marker)
    raise ValueError("阿里云盘目录未完整读取，无法确认路径")
