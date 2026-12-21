"""迅雷路径查找和物理删除校验。"""
from urllib.parse import quote
from .ownership import valid_id


def find_child(adapter, url, filters, parent, name, kind, download):
    from ..base_adapter import AdapterProtocolError

    params = {"parent_id": parent, "filters": filters, "limit": 100}
    tokens = set()
    found = None
    for _ in range(500):
        body = adapter._download_api("", params) if download else adapter._request("GET", url, params=params)
        rows = body.get("files")
        if adapter._has_error(body) or not isinstance(rows, list):
            raise AdapterProtocolError("迅雷未返回有效的目录清单")
        for row in rows:
            if row.get("name") != name:
                continue
            if (found or not valid_id(row.get("id")) or (kind and row.get("kind") != kind)
                    or str(row.get("parent_id", parent)) != parent):
                raise AdapterProtocolError("无法核实迅雷文件所在目录")
            found = row
        token = body.get("next_page_token")
        if not token:
            return found
        if token in tokens or not rows:
            break
        tokens.add(token)
        params = dict(params, page_token=token)
    raise AdapterProtocolError("迅雷目录未完整读取")


def check_delete(adapter, url, ids, expected_parent):
    if not ids or not all(valid_id(fid) for fid in ids):
        raise ValueError("不能删除根目录或标识不明的文件")
    for fid in ids:
        binding = getattr(adapter._verified_paths, "bindings", {}).get(str(fid))
        parent = expected_parent if expected_parent is not None else (binding and binding[0])
        if not valid_id(parent):
            raise ValueError("缺少原目录信息，已停止删除")
        info = adapter._request("GET", url + "/" + quote(str(fid), safe=""))
        if (adapter._has_error(info) or str(info.get("id") or "") != str(fid)
                or str(info.get("parent_id") or "") != str(parent)
                or binding and (info.get("name"), info.get("kind")) != binding[1:]):
            raise ValueError("迅雷文件已移动或身份不明，已停止删除")
