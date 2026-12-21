"""Digest and write-result normalization shared by inventory and replica workers."""

DESTINATION_CONFLICTS = frozenset(
    f"destination_mismatch:{field}" for field in (
        "hash_mismatch", "size_mismatch", "duplicate_name", "is_directory",
        "fid_invalid", "fid_mismatch", "parent_fid_mismatch", "path_mismatch", "pick_code_mismatch",
    )
)


def valid_115_fid(fid):
    value = str(fid or "")
    return value.isascii() and value.isdecimal() and not value.startswith("0")


def content_digest(item):
    for name in ("content_hash", "contentHash", "sha1", "SHA1", "md5", "MD5", "etag", "Etag", "ETag", "ETAG"):
        value = str(item.get(name) or "").strip().strip('"').lower()
        if value:
            return value
    return ""


def uncertain_response(reason):
    if isinstance(reason, dict) and reason.get("uncertain") is True:
        return True
    message = str(reason).lower()
    return any(token in message for token in (
        "timeout", "timed out", "connection", "reset", "network", "http 5", "http 408", "request error",
        "uncertain", "invalid json", "jsondecode", "超时", "断开", "解析失败", "网络", "回执", "连接"))
