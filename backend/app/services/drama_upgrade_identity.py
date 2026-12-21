"""跨账号洗版只接受真实云盘标识，逐段列目录复核，禁止用本地路径缓存替代远端证据。"""

from datetime import datetime, timezone
import hashlib
import posixpath
from urllib.parse import unquote

from app.core.net_safety import extract_real_115_web_cookie, is_masked_secret_placeholder
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services import drive_trash
from app.services.drama_cross_drive import json_object, restricted_role, valid_saved_fid
from app.services.drive_account_lsdir_cache import _parse_remote_datetime, normalize_lsdir_items
from app.services.lsdir_engine.profiles import get_drive_scan_profile
from app.services.storage_identity import real_fid


class Review(Exception):
    """只传固定的中文提示，严禁透传网盘响应、凭据和私有路径。"""


def account_id(raw):
    if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).isdecimal():
        return 0
    return int(raw) if len(str(raw)) <= 10 else 0


def genuine(fid):
    text = str(fid or "")
    return (real_fid(fid) and valid_saved_fid(fid) and len(text) <= 128 and text == text.strip()
            and unquote(text) == text and ":" not in text and text.isprintable())


def account(db, aid, name, drive, *, old=False):
    row = db.get(DriveAccount, aid, populate_existing=True) if aid else None
    label = "旧账号" if old else "新账号"
    if not row or not name or row.name != name or row.drive_type != drive:
        raise Review(label + "不存在或归属不符")
    if (not row.enabled or row.runtime_status not in (None, "", "active") or row.probe_fail_count
            or restricted_role(row)):
        raise Review(label + "已停用、连接异常或仅供播放")
    if drive not in AdapterFactory.ADAPTER_MAP or drive in {"local", "openlist"}:
        raise Review(label + "不是原生网盘")
    if old:
        require_recycle(AdapterFactory.get_adapter_class(drive), drive)
        # 三种原生回收接口都需要网页登录态，电视令牌和只读开放接口不能替代。
        if row.config_json is None and row._config_json_stored:
            raise Review("旧账号配置无法读取")
        cfg = (json_object(row.config_json) if row.config_json is not None
               else AdapterRegistry.deserialize_cookie(drive, row.cookie))
        cookie = cfg.get("cookie")
        if (not isinstance(cookie, str) or not cookie.strip() or is_masked_secret_placeholder(cookie)
                or (drive == "115" and not extract_real_115_web_cookie(cookie)) or cfg.get("read_only")):
            raise Review("旧账号缺少有效写入凭据")
    return row


def _credentials(row):
    cfg = AdapterRegistry.parse_config_json(row.drive_type, row.config_json, row.cookie)
    keys = set()
    for raw in (row.cookie, cfg.get("cookie")):
        pairs = []
        for part in str(raw or "").split(";"):
            if part.strip():
                key, _, value = part.partition("=")
                pairs.append((key.strip(), value.strip()))
        if pairs:
            keys.add(("cookie", hashlib.sha256(repr(sorted(pairs)).encode()).digest()))
    for key in ("open_access_token", "open_refresh_token", "access_token", "refresh_token"):
        token = str(cfg.get(key) or "").strip()
        if token:
            keys.add((key, hashlib.sha256(token.encode()).digest()))
    return keys


def check_distinct_credentials(source, account):
    if source.drive_type == account.drive_type and _credentials(source) & _credentials(account):
        raise Review("新旧账号使用相同登录凭据，无法确认独立归属")


def require_recycle(adapter, drive):
    safe, semantics, _ = drive_trash.get_drive_safe_trash_capability(drive)
    if (not safe or semantics != "recycle" or drive not in AdapterFactory.ADAPTER_MAP
            or getattr(adapter, "delete_semantics", None) != "recycle"
            or getattr(adapter, "supports_soft_delete", None) is not True
            or getattr(adapter, "supports_recycle", None) is not True
            or not all(callable(getattr(adapter, method, None)) for method in ("delete", "recycle_list", "recycle_restore"))):
        raise Review("旧网盘不支持可还原的原生回收站")


def check_binding(adapter, row):
    if (getattr(adapter, "account_name", None) != row.name or getattr(adapter, "DRIVE_TYPE", None) != row.drive_type
            or getattr(adapter, "is_active", False) is not True or getattr(adapter, "tv_only", False)
            or getattr(adapter, "read_only", False)):
        raise Review("网盘登录已失效或适配器与账号不符")


def timestamp(value):
    # Cached and normalized provider values have already been converted to UTC.
    dt = value if isinstance(value, datetime) else _parse_remote_datetime(value)
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def check_path(path):
    if (not path.startswith("/") or len(path) > 512 or "\\" in path or unquote(path) != path
            or not path.isprintable() or any(p != p.strip() or p in {"", ".", ".."} for p in path[1:].split("/"))):
        raise Review("文件路径无效")


def live_file(adapter, item):
    path = item["path"]
    check_path(path)
    parent = str(get_drive_scan_profile(adapter.DRIVE_TYPE).root_fid)
    parts = path[1:].split("/")
    for index, name in enumerate(parts):
        result = adapter.ls_dir(parent)
        if (not isinstance(result, dict) or str(result.get("code")) != "0"
                or str(result.get("status", 200)) != "200" or result.get("truncated")):
            raise Review("网盘实时目录读取失败")
        data = result.get("data")
        rows = data.get("list") if isinstance(data, dict) else None
        if (not isinstance(rows, list) or data.get("truncated") or data.get("has_more")
                or str(data.get("total", len(rows))) != str(len(rows))):
            raise Review("网盘实时目录不完整")
        matches = [r for r in rows if str(r.get("file_name") or r.get("name") or "").casefold() == name.casefold()]
        if len(matches) != 1 or not genuine(matches[0].get("fid")):
            raise Review("远端文件不存在或有同名冲突")
        raw = matches[0]
        entry, = normalize_lsdir_items("/", matches)
        directory = index < len(parts) - 1
        if (entry["is_dir"] != directory or (not directory and str(raw.get("file_type")) == "0")
                or (not directory and isinstance(raw.get("size"), (bool, float)))):
            raise Review("远端文件类型不符")
        if directory:
            parent = entry["fid"]
    if (entry["fid"] != item["fid"] or type(item["size"]) is not int or item["size"] <= 0
            or item["size"] != entry["size"]):
        raise Review("文件标识或大小发生变化，或新文件尚未完整落盘")
    entry.update(parent=parent, version=raw.get("version") or raw.get("etag"))
    return entry


def check_version(old, cached, remote):
    stamp = timestamp(cached.updated_at_remote)
    digest = cached.content_hash
    explicit = getattr(old, "version", None) or getattr(old, "etag", None)
    if not (stamp or digest or explicit):
        raise Review("旧文件缺少可信版本记录")
    ingested = getattr(old, "ingested_at", None)
    if stamp and (stamp <= 0 or stamp != timestamp(remote["updated_at_remote"])
                  or (ingested and stamp != timestamp(ingested))):
        raise Review("旧文件修改时间已变化")
    if (digest and digest != remote["content_hash"]) or (explicit and explicit != remote["version"]):
        raise Review("旧文件内容或版本已变化")


def check_pair(src, dest):
    if posixpath.basename(src["name"]).casefold() == dest["name"].casefold():
        if any(src[k] != dest[k] for k in ("size", "version", "content_hash", "updated_at_remote")):
            raise Review("新旧文件同名，但大小或版本冲突")
