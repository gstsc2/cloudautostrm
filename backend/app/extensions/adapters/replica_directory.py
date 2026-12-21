"""Fresh, complete, root-relative listings for managed file removal."""


def _children(adapter, parent):
    reply = adapter.ls_dir(parent)
    data = reply.get("data") or {}
    rows = data.get("list")
    if (reply.get("code") not in (0, "0", 200, "200") or reply.get("success") is False
            or reply.get("ok") is False or reply.get("status") not in (None, 200, "200")
            or not isinstance(rows, list) or data.get("has_more") or data.get("truncated")
            or data.get("partial") or int(data.get("total") or 0) > len(rows)):
        raise RuntimeError("unverified_replica_directory")
    return rows


def _ancestor_chain(adapter, path):
    chain = ["0"]
    for piece in path.strip("/").split("/"):
        if piece in {"", ".", ".."}:
            raise RuntimeError("invalid_replica_directory")
        parent = chain[-1]
        hits = [r for r in _children(adapter, parent) if (r.get("file_name") or r.get("name")) == piece]
        if len(hits) != 1:
            raise RuntimeError("ambiguous_replica_parent")
        row = hits[0]
        fid = str(row.get("fid") or "").strip()
        if (not fid or fid in chain or not (row.get("dir") or row.get("is_dir"))
                or any(str(row[k]) != parent for k in ("parent_fid", "pid", "pdir_fid") if row.get(k) is not None)):
            raise RuntimeError("unverified_replica_parent")
        chain.append(fid)
    return tuple(chain)


def replica_directory(adapter, path, *, confirm_ancestors=False):
    chain = _ancestor_chain(adapter, path)
    children = _children(adapter, chain[-1])
    if confirm_ancestors and _ancestor_chain(adapter, path) != chain:
        raise RuntimeError("replica_directory_moved")
    return chain, children
