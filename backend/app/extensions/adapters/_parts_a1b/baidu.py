"""百度协议中的错误和路径字段。"""


def error_code(payload, *, count=None):
    if not isinstance(payload, dict):
        return 1
    code = int(payload.get("errno") or 0) or int(payload.get("error_code") or 0)
    if code or count is None:
        return code
    if "info" in payload:
        rows = payload["info"]
        if not isinstance(rows, list):
            return 1
        for row in rows:
            if code := error_code(row):
                return code
        if len(rows) != count:
            return 1
    return 0 if "errno" in payload or "error_code" in payload else 1


def convert(item):
    path = str(item.get("path") or "")
    folder = int(item.get("isdir") or 0) == 1
    return dict(fid=path, path=path, file_name=path.split("/")[-1], dir=folder,
                file_type=0 if folder else 1, size=item.get("size", 0),
                updated_at=item.get("server_mtime", 0), md5=str(item.get("md5") or ""),
                share_fid_token=str(item.get("fs_id") or ""))


class PartialShare(list):
    """预览可显示已读取部分，执行器必须拒绝截断结果。"""
    def __init__(self, rows, code):
        super().__init__(rows)
        self.error_code = code
