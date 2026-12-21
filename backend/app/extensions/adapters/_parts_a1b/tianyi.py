"""天翼个人空间写操作的共同前置检查。"""
import re

from .ownership import valid_id


def personal_only(adapter):
    if getattr(adapter, "_storage_space", "personal") != "personal":
        raise ValueError("家庭云暂不支持此操作，已阻止访问个人云")


def keep_days(value):
    text = str(value).strip()
    if not re.fullmatch(r"[1-9][0-9]{0,2}", text) or int(text) > 365:
        raise ValueError("回收站保留天数请填写 1 到 365 的整数，已停止清理")
    return int(text)


def failed(payload):
    return (payload.get("success", True) not in (True, "true", "1")
            or payload.get("code") not in (None, 0, "0", 200, "200")
            or any(payload.get(key) not in (None, "", "0", 0) for key in ("res_code", "errorCode", "error_code")))


def verified_targets(adapter, ids):
    targets = []
    for raw in ids:
        if not valid_id(raw):
            raise ValueError("不能操作根目录或标识不明的文件")
        fid = str(raw).strip()
        info = adapter._get_file_info(fid)
        if not isinstance(info, dict) or adapter._has_api_error(info) or failed(info):
            raise ValueError("无法获取天翼文件详情，已停止操作")
        actual = info.get("fileId")
        if not valid_id(actual) or str(actual).strip() != fid or info.get("familyId") not in (None, "", 0, "0"):
            raise ValueError("天翼返回的文件与目标不一致，已停止操作")
        flag = str(info.get("isFolder")).lower()
        if flag not in {"true", "false", "1", "0"}:
            raise ValueError("无法确认天翼文件类型，已停止操作")
        targets.append(dict(fileId=fid, fileName=info.get("fileName") or "", isFolder=int(flag in {"true", "1"})))
    return targets


def task_id(payload):
    if isinstance(payload, dict):
        if failed(payload):
            raise ValueError("天翼未接受本次任务")
        payload = payload.get("taskId") or payload.get("task_id") or payload.get("data")
    if not valid_id(payload) or not re.fullmatch(r"[a-zA-Z0-9_-]+", str(payload)):
        raise ValueError("天翼未返回有效的任务编号")
    return str(payload)


def check_task(payload, expected):
    if (not isinstance(payload, dict) or failed(payload)
            or str(payload.get("taskId", expected)) != str(expected)
            or str(payload.get("task_id", expected)) != str(expected)):
        raise ValueError("天翼任务回执异常，无法确认执行结果")
    return payload
