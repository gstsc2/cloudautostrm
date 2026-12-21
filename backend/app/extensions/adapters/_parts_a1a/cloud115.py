"""115 下载与分页的响应检查。"""
from urllib.parse import urlsplit


def positive_id(value):
    value = str(value or "").strip()
    return value if value.isascii() and value.isdigit() and not value.startswith("0") else ""


def download_url(data):
    if isinstance(data, dict):
        for entry in (data, *data.values()):
            if not isinstance(entry, dict):
                continue
            url = entry.get("url")
            if isinstance(url, dict):
                url = url.get("url")
            if isinstance(url, str):
                parsed = urlsplit(url.strip())
                if parsed.scheme in ("http", "https") and parsed.hostname:
                    return url.strip()
    return ""


def limited(response, payload):
    codes = [getattr(response, "status_code", None)]
    if isinstance(payload, dict):
        codes.extend(payload.get(k) for k in ("code", "errno", "errNo"))
    return next((int(c) for c in codes if str(c) in ("40140121", "405", "429", "40501", "99")), None)


class FlatProgress:
    """流式扫描只保留编号。非相邻的重叠页也必须在交给缓存前整页拒绝。"""

    def __init__(self):
        self.seen = set()

    def accept(self, data, rows, offset):
        if len(rows) != len(data["data"]) or ("offset" in data and str(data["offset"]) != str(offset)):
            return False
        for row in rows:
            fid = str(row.get("fid") or "").strip()
            if fid in ("", "None", "null") or not str(row.get("file_name") or "").strip():
                return False
            # 大目录中的十进制编号按整数保存，避免常驻字符串和整条文件记录。
            key = int(fid) if fid.isascii() and fid.isdecimal() and len(fid) <= 20 else fid
            if key in self.seen:
                return False
            self.seen.add(key)
        return True


def offline_cid(adapter, save_dir):
    target = "/" + str(save_dir or "").strip().strip("/")
    if any(part in ("", ".", "..") for part in target[1:].split("/")):
        raise ValueError("请选择根目录以外的离线下载文件夹")
    found = adapter.get_fids([target])
    if not found:
        adapter.mkdir(target)
        # 创建回执不能证明目录还在预期路径，重新逐层定位。
        found = adapter.get_fids([target])
    if found and len(found) == 1:
        item = found[0]
        cid = positive_id(item.get("fid"))
        if cid and item.get("file_path") == target and item.get("dir") is True:
            return cid
    raise RuntimeError("OFFLINE_SUBMIT_FAILED: 无法确认离线下载文件夹，已停止提交")
