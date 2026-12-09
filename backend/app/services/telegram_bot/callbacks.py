from __future__ import annotations


def cb(*parts: object) -> str:
    return ":".join([str(x) for x in parts if x is not None and str(x) != ""])


def parse_callback(data: str) -> list[str]:
    return [str(x) for x in str(data or "").split(":") if str(x) != ""]


def task_quality_flush_cb(task_id: int) -> str:
    """v2.59.0: 追剧任务「⚡ 立刻转存」内联回调标识。"""
    return cb("tsk", "qflush", int(task_id))
