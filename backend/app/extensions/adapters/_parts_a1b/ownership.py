"""转存回执和完整目录差集。仅在当前保存调用期间共享源文件证据。"""
from contextlib import contextmanager
from contextvars import ContextVar
from collections import Counter
import time

save_plan = ContextVar("save_plan", default=())
_prepared = ContextVar("prepared_snapshot", default=None)
ROOT_IDS = {"", "0", "-1", "-11", "root", "/", "none", "null"}


def valid_id(value):
    return type(value) in (str, int) and str(value).strip().lower() not in ROOT_IDS


def complete_rows(payload):
    if not isinstance(payload, dict) or payload.get("code", 0 if payload.get("status") in (200, "200") else 1) not in (0, "0"):
        return None
    data = payload.get("data")
    meta = payload.get("metadata", {})
    if not isinstance(data, dict) or not isinstance(meta, dict) or payload.get("status") not in (200, "200", None):
        return None
    rows = data.get("list")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return None
    for box in (payload, data, meta):
        for key in ("truncated", "_has_more", "has_more", "has_next", "hasMore", "sampled", "next_cursor", "next_marker", "early_stopped", "error_code"):
            if box.get(key) not in (None, "", False, "0", "false"):
                return None
        for key in ("_total", "total"):
            total = box.get(key)
            if total is not None and (not str(total).isdigit() or str(total) != str(len(rows))):
                return None
    return rows


class Snapshot(dict):
    """保持 fid → 名称映射兼容，同时区分已证实的空目录和手填空字典。"""
    def __init__(self, folder):
        super().__init__()
        self.folder = str(folder)
        self.rows = {}


@contextmanager
def save_evidence(adapter, folder, plan):
    # 夸克保存接口在写后将快照转成集合，须在发出写请求前确认快照可用。
    prepared = None
    if getattr(adapter, "DRIVE_TYPE", "") == "quark" and callable(getattr(adapter, "snapshot_dest_dir_items", None)):
        before = adapter.snapshot_dest_dir_items(folder)
        if before is None:
            raise RuntimeError("无法核实目标目录，已停止转存")
        prepared = adapter, str(folder), before
    token = save_plan.set(plan)
    previous = _prepared.set(prepared)
    try:
        yield
    finally:
        _prepared.reset(previous)
        save_plan.reset(token)


def snapshot(adapter, folder, limit):
    prepared = _prepared.get()
    if prepared and prepared[0] is adapter and prepared[1] == str(folder):
        return prepared[2]
    rows = complete_rows(adapter.ls_dir(folder, max_items=limit + 1 if limit > 0 else 0))
    if rows is None or (limit > 0 and len(rows) > limit):
        return None
    result = Snapshot(folder)
    for row in rows:
        fid = adapter._extract_dir_item_fid(row)
        name = adapter._extract_dir_item_name(row)
        if not valid_id(fid) or not name or fid in result:
            return None
        result[fid] = name
        result.rows[fid] = row
    return result


def matches(row, source):
    if row.get("dir") or row.get("is_dir") or not source.file_size:
        return False
    size = row.get("size", row.get("file_size"))
    if str(size) != str(source.file_size) or source.file_size <= 0:
        return False
    for key, expected in (source.fingerprints or {}).items():
        if str(row.get(key) or "").strip().lower() != str(expected).strip().lower():
            return False
    return True


def align(adapter, folder, names, before, limit, timeout, interval, partial):
    plan = save_plan.get()
    if (not names or not isinstance(before, Snapshot) or before.folder != str(folder)
            or list(names) != [item.origin_name for item in plan]):
        return []
    counts = Counter(names)
    old_names = set(before.values())
    sources = {str(item.fid) for item in plan}
    deadline = time.monotonic() + max(0, timeout)
    while True:
        after = adapter.snapshot_dest_dir_items(folder, max_items=limit)
        if not isinstance(after, Snapshot) or any(after.get(k) != v for k, v in before.items()):
            return []
        by_name = {}
        for fid, name in after.items():
            if fid not in before:
                by_name.setdefault(name, []).append(fid)
        aligned = []
        for item in plan:
            name = item.origin_name
            ids = by_name.get(name, [])
            ok = (counts[name] == 1 and name not in old_names and len(ids) == 1
                  and ids[0] not in sources and matches(after.rows[ids[0]], item))
            aligned.append(ids[0] if ok else "")
        if all(aligned):
            return aligned
        if time.monotonic() >= deadline or all(name in by_name or name in old_names for name in names):
            return aligned if partial else []
        time.sleep(max(0.1, interval))


def validate_receipt(values, before=None, sources=(), *, native=True):
    # 兼容未声明盘种的旧插件，它们的回执是自定义编号，不沿用原生盘的根目录约定。
    def valid(value):
        return valid_id(value) if native else type(value) in (str, int) and bool(str(value).strip())

    if not isinstance(values, list):
        raise ValueError("网盘未返回有效的转存文件清单")
    ids = [str(v).strip() for v in values if valid(v)]
    if (len(set(ids)) != len(ids) or set(ids).intersection(before or ())
            or set(ids).intersection(map(str, sources))
            or any(v not in (None, "") and not valid(v) for v in values)):
        raise ValueError("转存回执中有重复、无效或已有文件，已停止后续操作")
    return [str(v).strip() if v is not None else "" for v in values]
