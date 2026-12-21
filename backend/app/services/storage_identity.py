"""Only genuine provider IDs may become anchors or transfer evidence."""


def real_fid(value):
    text = str(value or "").strip()
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return False
    normalized = text.casefold()
    return (normalized not in {"", ".", "..", "0", "-1", "root", "none", "null", "unknown"}
            and "/" not in text and "\\" not in text and "\x00" not in text
            and not normalized.startswith(("path:", "temp:", "olp:")))


def valid_file_id(value, drive_type, path):
    if real_fid(value):
        return True
    if not value or value != path or not path.startswith("/") or path == "/":
        return False
    from app.extensions.adapters.adapter_factory import AdapterFactory

    drive = drive_type.strip().lower()
    return drive in {"baidu", "openlist", "local"} or getattr(AdapterFactory.get_adapter_class(drive), "path_addressed", False) is True
