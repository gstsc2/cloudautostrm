"""夸克转存与异步查询共用的回执判定。目录中的同名文件不能充当回执。"""


def error_code(body: dict) -> str:
    """先读业务错误，尤其是带空 data 的 410004。只接受整数或对应的十进制字符串。"""
    if not isinstance(body, dict):
        return "invalid_response"
    data = body.get("data")
    parts = (body, data) if isinstance(data, dict) else (body,)
    if any(str(part.get("code")).strip() == "410004" or part.get("conflict") or part.get("conflict_code")
           for part in parts):
        return "410004"
    for part in parts:
        code = str(part.get("code", 0))
        if code != "0":
            return code if code.isascii() and code.isdigit() else "invalid_code"
        if part.get("ok") is False or part.get("success") is False:
            return "denied"
        if part.get("data_missing"):
            return "data_missing"
    if str(body.get("status", 200)) != "200":
        return "invalid_status"
    return ""


def task_status(data: dict) -> int | None:
    if not isinstance(data, dict):
        return None
    status = str(data.get("status", data.get("task_status")))
    if status != str(data.get("task_status", status)) or status not in ("-1", "0", "1", "2", "3"):
        return None
    return int(status)


def task_id(body: dict) -> str:
    data = body.get("data") or {}
    return str(data.get("task_id") or data.get("taskId") or body.get("task_id") or body.get("taskId") or "").strip()


def saved_fids(data: dict) -> list[str]:
    if not isinstance(data, dict) or (("status" in data or "task_status" in data) and task_status(data) != 2):
        return []
    save_as = data.get("save_as", {})
    if not isinstance(save_as, dict):
        return []
    values = save_as.get("save_as_top_fids") or data.get("save_as_top_fids")
    if not isinstance(values, list) or any(type(fid) not in (str, int) for fid in values):
        return []
    return [str(fid).strip() for fid in values]
