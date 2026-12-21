"""实时目录协议与移动回执。"""
import inspect
import logging
import re
from typing import Any

from app.core.net_safety import scrub_sensitive_text

logger = logging.getLogger(__name__)


def accepted_code(code):
    return not isinstance(code, bool) and code in (None, 0, "0")


def _list_entries(adapter: Any, pdir_fid: str, *, strict: bool = False) -> list[dict[str, Any]]:
    """安全决策只接受完整、成功且能辨识每一个条目的实时目录。"""
    from .applier import _entry_name
    try:
        ls = adapter.ls_dir
        params = inspect.signature(ls).parameters
        options = {"max_items": 0, "refresh": True}
        if not any(p.kind == p.VAR_KEYWORD for p in params.values()):
            options = {k: v for k, v in options.items() if k in params}
        payload = ls(pdir_fid, **options)
        data = payload.get("data") if isinstance(payload, dict) else None
        entries = data.get("list") if isinstance(data, dict) else None
        if (not isinstance(entries, list) or payload.get("code") not in (0, "0")
                or isinstance(payload["code"], bool) or data.get("has_more") in (True, "1")
                or any(not isinstance(e, dict) or not _entry_name(e) for e in entries)):
            raise OSError("目录列表不完整或网盘返回错误")
        return entries
    except Exception as exc:
        logger.warning("无法核实目录内容：%s", scrub_sensitive_text(str(exc)))
        if strict:
            raise OSError("无法核实目录内容，已停止操作") from exc
        return []


def derive_moved_fid(fid, destination, response):
    from .applier import _is_path_fid
    data = response.get("data") if isinstance(response, dict) else None
    if isinstance(data, dict) and data.get("fid"):
        return str(data["fid"])
    return destination if _is_path_fid(fid) else str(fid)


def reconcile_replace_backups(adapter, dir_fid, final_name, entries, source_fid, *, reserved=(),
                              replaced_old_fid=None, backup_fid=None, backup_size=0):
    """Recover only reserved backups of this exact target under the account write lock."""
    from .applier import (_entry_is_dir, _entry_name, _norm_compare_fid, _delete_fids,
                          _derive_renamed_fid, _entry_size)

    if not reserved:
        return entries

    files = [e for e in entries if not _entry_is_dir(e)]
    backups = [e for e in files if re.fullmatch(r"\.replace_bak_[0-9a-fA-F]{8}_" + re.escape(final_name), _entry_name(e))
               or (_entry_name(e) in reserved and re.fullmatch(r"\.rbak\.[0-9a-f]{8}(?:\.[^/]+)?", _entry_name(e)))]
    backups = [e for e in backups if _entry_name(e) in reserved]
    if not backups:
        return entries

    def fid(entry):
        return str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "")

    if len(backups) != 1 or not replaced_old_fid:
        raise OSError("占位记录不完整，保留文件等待确认")
    staged = backups[0]
    expected = backup_fid or _derive_renamed_fid(replaced_old_fid, _entry_name(staged), None)
    if (_norm_compare_fid(fid(staged)) != _norm_compare_fid(expected)
            or (backup_size and _entry_size(staged) != backup_size)):
        raise OSError("占位文件身份已变更，拒绝删除或还原")
    live = [e for e in files if _entry_name(e) == final_name]
    if len(live) > 1 or any(not fid(e) for e in live):
        raise OSError("目标文件身份不明，保留占位文件")
    protected = {_norm_compare_fid(source_fid), "", *(_norm_compare_fid(fid(e)) for e in live)}
    if any(_norm_compare_fid(fid(e)) in protected for e in backups):
        raise OSError("无法安全识别替换备份")
    if live:
        if not _delete_fids(adapter, [fid(e) for e in backups]):
            raise OSError("清理替换备份失败")
    else:
        resp = adapter.rename(fid(backups[0]), final_name)
        if not isinstance(resp, dict) or not accepted_code(resp.get("code")):
            raise OSError("恢复替换备份失败")
    current = _list_entries(adapter, dir_fid, strict=True)
    old_names = {_entry_name(b) for b in backups}
    if (any(_entry_name(e) in old_names for e in current)
            or not any(_entry_name(e) == final_name and not _entry_is_dir(e) for e in current)):
        raise OSError("替换备份处理尚未确认")
    return current


def _confirm_backup(adapter, parent, name, backup_name, fid):
    from .applier import _entry_is_dir, _entry_name, _norm_compare_fid

    entries = _list_entries(adapter, parent, strict=True)
    copies = [e for e in entries if _entry_name(e) == backup_name and not _entry_is_dir(e)]
    if len(copies) != 1 or any(_entry_name(e) == name for e in entries):
        raise OSError("旧文件尚未确认完成占位")
    entry = copies[0]
    actual = entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id")
    if not actual or _norm_compare_fid(str(actual)) != _norm_compare_fid(fid):
        raise OSError("占位文件标识不符")
