"""UC 分享分页和写入任务的完成条件。"""
from .ownership import valid_id, validate_receipt


def share_items(adapter, url, params):
    rows, seen = [], set()
    total = None
    for page in range(1, 501):
        response = adapter._send_request("GET", url, params=dict(params, _page=page))
        result = adapter._safe_json(response)
        if result.get("code") not in (0, "0"):
            return result
        batch = (result.get("data") or {}).get("list")
        meta = result.get("metadata") or {}
        hint = meta.get("_total")
        if hint is not None:
            if total is not None and total != int(hint):
                break
            total = int(hint)
        if not isinstance(batch, list):
            break
        for item in batch:
            fid = item.get("fid")
            if not valid_id(fid) or str(fid) in seen or not item.get("file_name"):
                raise ValueError("UC 分享存在缺失或重复的文件")
            seen.add(str(fid))
            rows.append(adapter._normalize_item_file_name(item))
        more = meta.get("_has_more", meta.get("has_more", result["data"].get("has_more")))
        if total is not None and (len(rows) > total or not batch and len(rows) < total):
            break
        if more in (True, "1") and (not batch or total == len(rows)):
            break
        if more in (False, "0") and total is not None and total > len(rows):
            break
        if total == len(rows) or total is None and (not batch or more in (False, "0")):
            result["data"]["list"] = rows
            return result
    raise ValueError("UC 分享清单不完整，请稍后重试")


def register(adapter, result, before, sources):
    if result.get("code") not in (0, "0") or result.get("status") not in (200, "200", None):
        return result
    data = result.get("data")
    if not isinstance(data, dict):
        raise ValueError("UC 未返回转存结果")
    job = data.get("task_id") or result.get("task_id")
    if valid_id(job):
        contexts = adapter._save_task_contexts
        if len(contexts) >= 512:
            contexts.pop(next(iter(contexts)), None)
        contexts[str(job)] = (frozenset(before), tuple(sources))
    else:
        ids = validate_receipt(data.get("save_as_top_fids"), before, sources)
        if not ids or not all(ids) or len(ids) != len(sources):
            raise ValueError("UC 转存回执不完整")
        data.update(_sync=True, save_as_top_fids=ids)
    return result


def check_receipt(adapter, job, data):
    context = adapter._save_task_contexts.get(str(job))
    if context is None:
        return
    before, sources = context
    saved = data.get("save_as") or {}
    ids = saved.get("save_as_select_top_fids", saved.get("save_as_top_fids"))
    confirmed = validate_receipt(ids, before, sources)
    if before is None or not all(confirmed) or len(confirmed) != len(sources):
        raise ValueError("无法确认 UC 中转目录中的新文件，已停止移动")
    adapter._save_task_contexts.pop(str(job), None)


def move(adapter, ids, folder):
    if not ids or not all(valid_id(fid) for fid in ids) or folder is None or not str(folder).strip():
        return {"code": 1, "message": "缺少有效的待移动文件或目标目录"}
    for offset in range(0, len(ids), 100):
        result = adapter.move_file(ids[offset:offset+100], folder)
        if not isinstance(result, dict) or "code" not in result:
            return {"code": 1, "message": "UC 未返回移动结果"}
        if result.get("code") not in (0, "0"):
            return result
        data = result.get("data")
        job = data.get("task_id") if isinstance(data, dict) else None
        if not valid_id(job) or result.get("status") not in (None, 200, "200"):
            return {"code": 1, "message": "UC 未返回移动任务编号，无法确认移动结果"}
        result = adapter.query_task(str(job))
        if not isinstance(result, dict):
            return {"code": 1, "message": "UC 未返回移动任务结果"}
        data = result.get("data")
        if (result.get("code") not in (0, "0") or result.get("status") not in (None, 200, "200")
                or not isinstance(data, dict) or data.get("status") not in (2, "2")):
            return {"code": result.get("code") if result.get("code") not in (0, "0", None) else 1,
                    "message": "UC 未确认文件移动成功"}
    return {"code": 0, "message": "移动完成"}
