"""移动云盘回执校验。签到清理只接受本次创建返回的一次性凭据。"""
from dataclasses import dataclass


def valid_id(value):
    return (type(value) in (str, int) and str(value).strip().lower() not in
            ("", "0", "/", "root", "none", "null", "-1"))


def checked_payload(payload, *, writing=False):
    if not isinstance(payload, dict) or not payload:
        raise RuntimeError("移动云盘未返回操作结果，请稍后重试")
    code = str(payload.get("code", ""))
    success = payload.get("success", None)
    if (code not in ("", "0", "0000") or ("success" in payload and success is not True)
            or payload.get("error") or payload.get("ok") is False or payload.get("state") is False
            or str(payload.get("errorCode", "0")) not in ("0", "0000", "")
            or writing and success is not True and not code):
        if writing:
            raise RuntimeError("请求过于频繁，请稍后重试" if code == "429" else "移动云盘未确认操作成功，请核对文件")
        msg = payload.get("desc") or payload.get("message") or "移动云盘未确认操作成功"
        raise RuntimeError(f"[code={code}] {msg}" if code else msg)
    data = payload.get("data", payload)
    if writing:
        check_write(payload)
        check_write(data)
    return data


def check_write(data):
    if not isinstance(data, dict) or not data:
        raise RuntimeError("移动云盘未确认操作成功，请核对文件后重试")
    for key in ("success", "ok", "state"):
        if key in data and data[key] is not True:
            raise RuntimeError("移动云盘未确认操作成功，请核对文件后重试")
    if (data.get("error") or data.get("failed") or data.get("failedFileIds")
            or str(data.get("failedCount", 0)) != "0"
            or any(str(data.get(k, 0)) not in ("0", "0000") for k in ("code", "errorCode", "error_code", "errno"))
            or any(str(data.get(k, "")).strip().lower() in ("failed", "error", "fail", "-1", "3", "cancelled")
                   for k in ("status", "taskStatus"))):
        raise RuntimeError(data.get("message") or "移动云盘未确认操作成功，请核对文件后重试")
    for key in ("taskId", "taskID"):
        if key in data and not valid_id(data[key]):
            raise RuntimeError("移动云盘未返回有效的任务编号")


@dataclass
class _Marker:
    owner: object
    fid: str
    name: str


def created_marker(adapter, result, requested):
    data = checked_payload(result, writing=True)
    fid = data.get("fileId")
    name = requested["name"]
    if (not valid_id(fid) or result.get("exist") or data.get("exist") or data.get("reused") or data.get("partInfos")
            or data.get("uploadId") or data.get("fileName", data.get("name")) != name
            or data.get("name", name) != name or data.get("file_id", fid) != fid
            or data.get("id", fid) != fid or isinstance(data.get("size"), bool)
            or any(data.get(k) != requested[k] for k in ("parentFileId", "contentHash", "size", "type"))):
        return None
    return {"fileId": str(fid), "fileName": name, "_marker": _Marker(adapter, str(fid), name)}


def owns_marker(adapter, item):
    marker = item.get("_marker") if isinstance(item, dict) else None
    return (isinstance(marker, _Marker) and marker.owner is adapter
            and item.get("fileId") == marker.fid and item.get("fileName") == marker.name)


def cleanup_marker(adapter, item):
    if not owns_marker(adapter, item):
        return False
    marker = item.pop("_marker")
    marker.owner = None  # 即使调用方复制了回执，也不能再次清理。
    return adapter._trash_cloud_files([marker.fid])


def share_pages(adapter, key, password, parent):
    result = {"caLst": [], "coLst": []}
    seen = set()
    total = 0
    for start in range(1, 100001, 200):
        page = adapter._get_share_info(key, password, parent, start, start + 199)
        if not isinstance(page, dict) or not any(k in page for k in result):
            break
        total = max(total, int(page.get("total") or page.get("totalCount") or 0),
                    int(page.get("caNum") or 0) + int(page.get("coNum") or 0))
        count = 0
        for field, long_key, short_key in (("caLst", "catalogID", "caID"), ("coLst", "contentID", "coID")):
            rows = page.get(field, [])
            if not isinstance(rows, list):
                raise ValueError("分享目录格式有误")
            for row in rows:
                fid = row.get(long_key) or row.get(short_key)
                if not valid_id(fid) or str(fid) in seen:
                    raise ValueError("分享目录缺少文件编号或有重复项")
                seen.add(str(fid))
            count += len(rows)
            result[field].extend(rows)
        more = page.get("hasMore", page.get("has_more"))
        if not count and start > 1:
            break
        if len(seen) >= total and str(more).lower() not in ("true", "1") and (
                count < 200 or total == len(seen) or more is False):
            return result
        if more is False:
            break
    raise ValueError("分享目录不完整，请稍后重试")
