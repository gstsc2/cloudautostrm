"""F-059: 冗余区台账查询、一键还原与按保留期清理服务。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import posixpath
from typing import Any

from sqlalchemy import desc, event, select
from sqlalchemy.orm import Session, object_session

from app.core.net_safety import validate_local_organize_path
from app.core.path_utils import media_identity
from app.db.config_store import read_config_raw, write_config_raw
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.services import drive_trash, media_sync_hooks, operation_logs
from app.services.lsdir_engine.profiles import get_drive_scan_profile
from app.services.monitor_organize import applier, local_adapter, runner
from app.services.monitor_organize.execution_boundary import provider_file_identity, storage_generation
from app.services.monitor_organize.remote_entries import accepted_code

logger = logging.getLogger(__name__)

REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY = "monitor_organize.redundant_account_dirs"


def normalize_and_validate_custom_redundant_path(raw_path: str) -> str:
    """校验并规范化单条云盘账号自定义冗余目录（拒绝 /、..、相对路径、控制字符及系统保留路径）。"""
    return applier.validate_redundant_root(
        raw_path,
        source_root="",
        target_root="",
        local=False,
        reject_reserved=True,
    )


def _normalize_account_redundant_map_raw(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"custom_enabled": False, "accounts": {}}
    custom_enabled = bool(raw.get("custom_enabled", False))
    raw_accounts = raw.get("accounts")
    cleaned: dict[str, str] = {}
    if isinstance(raw_accounts, dict):
        for k, v in raw_accounts.items():
            key_s = str(k or "").strip()
            val_s = str(v or "").strip()
            if not key_s or not val_s or not key_s.isdigit():
                continue
            acc_id_str = str(int(key_s))
            try:
                cleaned[acc_id_str] = normalize_and_validate_custom_redundant_path(val_s)
            except ValueError as exc:
                logger.debug("跳过非法存量自定义冗余目录 account_id=%s path=%r err=%s", acc_id_str, val_s, exc)
    return {"custom_enabled": custom_enabled, "accounts": cleaned}


def load_account_redundant_settings_raw(db: Session) -> dict[str, Any]:
    """读取 SystemConfig('monitor_organize.redundant_account_dirs') 原始规范配置（默认关闭，零迁移）。"""
    raw = read_config_raw(db, REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY)
    return _normalize_account_redundant_map_raw(raw)


def _collect_account_source_and_target_roots(db: Session, account: DriveAccount) -> tuple[list[str], list[str]]:
    acc_name = str(getattr(account, "name", "") or "").strip()
    if not acc_name:
        return [], []
    sources = list(
        db.scalars(
            select(MonitorSource).where(
                MonitorSource.account_name == acc_name,
                MonitorSource.source_type != "local",
            )
        ).all()
    )
    source_ids = [int(s.id) for s in sources]
    source_roots = [str(s.dir_path or "").strip() for s in sources if str(s.dir_path or "").strip()]
    target_roots: list[str] = []
    if source_ids:
        tasks = list(
            db.scalars(
                select(MonitorOrganizeTask).where(MonitorOrganizeTask.source_id.in_(source_ids))
            ).all()
        )
        target_roots = [str(t.target_root or "").strip() for t in tasks if str(t.target_root or "").strip()]
    return source_roots, target_roots


def validate_account_redundant_settings(
    db: Session,
    *,
    custom_enabled: Any,
    accounts: dict[str, Any],
    check_conflicts: bool = True,
) -> dict[str, Any]:
    """强校验按云盘账号自定义冗余目录配置：格式校验 + 同账号源目录/目标根目录重叠冲突校验。"""
    if not isinstance(custom_enabled, bool):
        raise ValueError("custom_enabled 必须为布尔值（true 或 false）")
    if not isinstance(accounts, dict):
        raise ValueError("accounts 必须为对象映射（<account_id>: <路径>）")
    normalized_accounts: dict[str, str] = {}
    for raw_k, raw_v in accounts.items():
        key_s = str(raw_k or "").strip()
        if not key_s:
            raise ValueError("账号键不能为空")
        try:
            acc_id = int(key_s)
            if acc_id <= 0:
                raise ValueError("账号 ID 必须为正整数")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"非法账号 ID：{raw_k}") from exc
        val_s = str(raw_v or "").strip()
        if not val_s:
            # 留空代表该账号回退默认 /冗余，不写入映射
            continue
        norm_path = normalize_and_validate_custom_redundant_path(val_s)
        if check_conflicts:
            account_row = db.get(DriveAccount, acc_id)
            if account_row is not None:
                source_roots, target_roots = _collect_account_source_and_target_roots(db, account_row)
                for src_root in source_roots:
                    applier.validate_redundant_root(
                        norm_path,
                        source_root=src_root,
                        target_root="",
                        local=False,
                        reject_reserved=True,
                    )
                for tgt_root in target_roots:
                    applier.validate_redundant_root(
                        norm_path,
                        source_root="",
                        target_root=tgt_root,
                        local=False,
                        reject_reserved=True,
                    )
        normalized_accounts[str(acc_id)] = norm_path
    return {
        "custom_enabled": bool(custom_enabled),
        "accounts": normalized_accounts,
    }


def get_account_redundant_settings(db: Session) -> dict[str, Any]:
    """返回全局开关、已保存账号映射与全部云盘账号当前生效冗余根目录清单。"""
    cfg = load_account_redundant_settings_raw(db)
    custom_enabled = bool(cfg.get("custom_enabled", False))
    saved_accounts: dict[str, str] = dict(cfg.get("accounts") or {})
    all_accounts = list(
        db.scalars(
            select(DriveAccount).order_by(
                DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc()
            )
        ).all()
    )
    account_items: list[dict[str, Any]] = []
    for acc in all_accounts:
        aid_str = str(int(acc.id))
        custom_root = saved_accounts.get(aid_str, "")
        is_overridden = bool(custom_enabled and custom_root)
        account_items.append(
            {
                "account_id": int(acc.id),
                "account_name": str(acc.name or ""),
                "drive_type": str(acc.drive_type or ""),
                "enabled": bool(acc.enabled),
                "custom_root": custom_root,
                "effective_root": custom_root if is_overridden else "/冗余",
                "overridden": is_overridden,
            }
        )
    return {
        "custom_enabled": custom_enabled,
        "accounts": saved_accounts,
        "account_items": account_items,
    }


def save_account_redundant_settings(
    db: Session,
    *,
    custom_enabled: bool,
    accounts: dict[str, Any],
) -> dict[str, Any]:
    validated = validate_account_redundant_settings(
        db,
        custom_enabled=bool(custom_enabled),
        accounts=accounts,
        check_conflicts=True,
    )
    write_config_raw(db, REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY, validated)
    db.flush()
    return get_account_redundant_settings(db)


def get_effective_custom_redundant_roots_map(db: Session) -> dict[int, str]:
    """当全局开关开启时，返回 {account_id: 自定义冗余根目录}；关闭时返回空字典。"""
    cfg = load_account_redundant_settings_raw(db)
    if not cfg.get("custom_enabled"):
        return {}
    out: dict[int, str] = {}
    for k, v in (cfg.get("accounts") or {}).items():
        ks = str(k or "").strip()
        if not ks.isdigit():
            continue
        aid = int(ks)
        if aid > 0 and v:
            out[aid] = str(v)
    return out


def get_effective_custom_redundant_root_for_account(db: Session, account_id: int | None) -> str | None:
    if account_id is None or isinstance(account_id, bool):
        return None
    if isinstance(account_id, int):
        aid = account_id
    else:
        s = str(account_id).strip()
        if not s.isdigit():
            return None
        aid = int(s)
    if aid <= 0:
        return None
    return get_effective_custom_redundant_roots_map(db).get(aid)


def is_path_in_custom_redundant_root(full_path: str | None, custom_root: str | None) -> bool:
    """精确判断云盘绝对路径是否等于或位于某自定义冗余根目录之下（避免 /隔离 误匹配 /隔离2）。"""
    if not full_path or not custom_root:
        return False
    norm_fp = "/" + str(full_path).strip().replace("\\", "/").strip("/")
    norm_root = "/" + str(custom_root).strip().replace("\\", "/").strip("/")
    if norm_root == "/":
        return False
    fp_low = norm_fp.lower()
    root_low = norm_root.lower()
    return fp_low == root_low or fp_low.startswith(f"{root_low}/")


def resolve_effective_redundant_root(
    db: Session,
    account_id: int | None,
    task_redundant_root: str | None = None,
    target_root: str = "/媒体库",
    *,
    source_root: str = "",
    local: bool = False,
    validate: bool = False,
) -> str:
    """单一真相源：解析本次监控整理任务生效的冗余根目录。

    优先级（v2.60.0）：
    1. 全局开关 custom_enabled=True 且当前云盘账号已配置自定义路径 → 强制接管该账号全部整理任务；
    2. 否则沿用单任务 task_redundant_root（非空时）或按 target_root 推导的默认 /冗余；
    3. validate=True 时经 applier.validate_redundant_root 二次复核阻断与源/目标重叠自循环。
    """
    fallback_root = str(task_redundant_root or "").strip() or applier.default_redundant_root(target_root)
    chosen = fallback_root
    if not local and account_id is not None:
        custom_root = get_effective_custom_redundant_root_for_account(db, account_id)
        if custom_root:
            chosen = custom_root
    if validate:
        return applier.validate_redundant_root(
            chosen,
            source_root=source_root,
            target_root=target_root,
            local=local,
        )
    return chosen


def parse_redundant_config(task: MonitorOrganizeTask | None) -> dict[str, Any]:
    target_root = str(getattr(task, "target_root", "") or "/媒体库")
    default_root = applier.default_redundant_root(target_root)
    raw = getattr(task, "redundant_config", None)
    parsed: dict[str, Any] = {}
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except Exception:
            parsed = {}
    elif isinstance(raw, dict):
        parsed = dict(raw)
    root = str(parsed.get("root") or default_root).strip() or default_root
    layout = str(parsed.get("layout") or "month").strip().lower()
    if layout not in {"month", "task", "flat"}:
        layout = "month"
    try:
        keep_days = max(0, min(3650, int(parsed.get("keep_days", 0) or 0)))
    except (TypeError, ValueError):
        keep_days = 0
    dedupe_by = parsed.get("dedupe_by")
    if not isinstance(dedupe_by, list) or not dedupe_by:
        dedupe_by = ["target_name", "size"]
    else:
        dedupe_by = [str(x).strip().lower() for x in dedupe_by if str(x).strip().lower() in {"target_name", "size", "fid"}] or ["target_name", "size"]
    return {
        "root": root,
        "layout": layout,
        "keep_days": keep_days,
        "dedupe_by": dedupe_by,
        "redundant_on_dedupe": bool(parsed.get("redundant_on_dedupe", False)),
    }


def _parse_log_detail(row: OperationLog) -> dict[str, Any]:
    if not row.detail_json:
        return {}
    try:
        data = json.loads(row.detail_json)
        return data if isinstance(data, dict) else {}
    except Exception as _exc:
        logger.debug("handled exception at services/monitor_organize/redundant.py:65: %s", _exc)
        return {}


_LOCAL_STAT_FIELDS = {"st_dev": "st_dev", "st_ino": "st_ino", "st_mtime_ns": "mtime_ns"}


def move_local_with_receipt(source, destination, *, dest_root=None, expected=None):
    """One exclusive move, including the final filename. Never infer ownership from the destination."""
    from app.core.path_utils import (copy_media_no_replace, ensure_world_readable_file, media_identity,
                                     verify_published_media)

    src = Path(validate_local_organize_path(str(source), field_name="src_path"))
    dst = Path(validate_local_organize_path(str(destination), field_name="dst_path"))
    local_adapter.check_parents(src)
    local_adapter.check_parents(dst, dest_root)
    original = media_identity(src) if expected is None else expected
    verify_published_media(original)
    if original["path"] != src.as_posix():
        raise ValueError("原文件路径已变化")
    if local_adapter._rename_exclusive(src, dst):
        receipt = dict(original, path=dst.as_posix())
    else:
        with local_adapter._quarantined_source(src, original) as isolated:
            receipt = copy_media_no_replace(isolated, dst, stop_at=dest_root)
            if receipt["size"] != original["size"]:
                raise OSError("跨卷复制未完成，已保留源文件")
            verify_published_media(receipt)
    verify_published_media(receipt)
    ensure_world_readable_file(dst, stop_at=dest_root)
    return receipt


def move_local_redundant(fid, red_dest, redundant_root, on_stage):
    from app.core.net_safety import scrub_sensitive_text

    try:
        receipt = move_local_with_receipt(fid, red_dest, dest_root=redundant_root)
    except (ValueError, OSError) as exc:
        return applier.ApplyOutcome(status="failed", error=scrub_sensitive_text(str(exc)))
    if on_stage:
        on_stage(red_dest, red_dest)
    return applier.ApplyOutcome(status="redundant", applied_file_fid=red_dest, dest_path=red_dest,
                                dest_fid=red_dest, redundant_identity=receipt, message=f"已移入冗余区：{red_dest}")


def _local_identity(dst_path: str, root: str | None) -> dict:
    path = Path(validate_local_organize_path(dst_path, field_name="dst_path"))
    local_adapter.check_parents(path, root)
    return media_identity(path)


def cloud_move_receipt(adapter, path, fid):
    """A completed move still needs an audit row if its identity cannot be confirmed."""
    try:
        return provider_file_identity(adapter, path, fid)
    except Exception as exc:
        logger.warning("无法核实冗余文件身份，禁止自动还原：%s", type(exc).__name__)
        return {}


def _storage_identity(source, account_id: int | None) -> dict:
    kind = str(source.source_type or "").strip().lower()
    return {
        "source_kind": kind,
        "account_id": None if kind == "local" else account_id,
        "storage_scope": {"source_id": source.id, "account_name": source.account_name,
                          "dir_path": source.dir_path, "recursive": source.recursive},
    }


@event.listens_for(OperationLog, "before_insert")
def _capture_move_identity(mapper, connection, row: OperationLog) -> None:
    """Verify the move receipt at insertion. An unverified row never grants purge rights."""
    if (row.module, row.action, row.status) != ("organize_redundant", "move", "success"):
        return
    detail = _parse_log_detail(row)
    source = connection.execute(
        select(MonitorSource.id, MonitorSource.source_type, MonitorSource.account_name, MonitorSource.dir_path,
               MonitorSource.recursive, DriveAccount.id.label("account_id"))
        .outerjoin(DriveAccount, DriveAccount.name == MonitorSource.account_name)
        .where(MonitorSource.id == detail.get("source_id"))
    ).one_or_none()
    if source is None:
        return
    storage = _storage_identity(source, source.account_id)
    session = object_session(row)
    receipt, generation = session.info.get("wash_receipt", (None, None)) if session else (None, None)
    receipt = detail.pop("move_identity", receipt)
    if "storage_generation" not in detail:
        detail["storage_generation"] = generation or storage_generation(connection, source)
    for key, value in storage.items():
        detail.setdefault(key, value)
    if storage["source_kind"] == "local":
        try:
            if (not isinstance(receipt, dict) or receipt != _local_identity(detail.get("dst_path"), detail.get("redundant_root"))
                    or any(key in detail and detail[key] != receipt[field] for key, field in _LOCAL_STAT_FIELDS.items())):
                raise ValueError("移入时的文件身份缺失或已变化")
        except (ValueError, OSError) as exc:
            logger.warning("无法记录冗余文件身份，禁止自动删除：%s", exc)
            receipt = {}
        for key, field in _LOCAL_STAT_FIELDS.items():
            detail[key] = receipt.get(field)
    else:
        detail["object_identity"] = receipt if isinstance(receipt, dict) else {}
    row.detail_json = json.dumps(detail, ensure_ascii=False)


def _successful_moves():
    return select(OperationLog).where(
        OperationLog.module == "organize_redundant", OperationLog.action == "move", OperationLog.status == "success"
    )


def get_redundant_stats(db: Session) -> dict[str, Any]:
    rows = db.scalars(_successful_moves().order_by(desc(OperationLog.id)).limit(2000))
    by_month: dict[str, dict[str, Any]] = {}
    total_size = 0
    active_count = 0
    roots: set[str] = set()
    for row in rows:
        detail = _parse_log_detail(row)
        if detail.get("restored") or detail.get("purged"):
            continue
        active_count += 1
        size = int(detail.get("size") or 0)
        total_size += size
        if detail.get("redundant_root"):
            roots.add(str(detail["redundant_root"]))
        month = row.started_at.strftime("%Y-%m") if row.started_at else "unknown"
        bucket = by_month.setdefault(month, {"month": month, "files": 0, "size_bytes": 0})
        bucket["files"] += 1
        bucket["size_bytes"] += size

    custom_cfg = load_account_redundant_settings_raw(db)
    custom_enabled = bool(custom_cfg.get("custom_enabled", False))
    custom_roots = sorted({v for v in (custom_cfg.get("accounts") or {}).values() if v}) if custom_enabled else []
    merged_roots = sorted(roots | set(custom_roots))
    default_display_root = (
        sorted(roots)[0]
        if roots
        else (custom_roots[0] if len(custom_roots) == 1 else "/冗余")
    )

    return {
        "root": default_display_root,
        "roots": merged_roots or ["/冗余"],
        "custom_enabled": custom_enabled,
        "custom_roots": custom_roots,
        "files": active_count,
        "size_bytes": total_size,
        "by_month": sorted(by_month.values(), key=lambda x: x["month"], reverse=True),
    }


def _iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _confirm_cloud_path_absent_strict(adapter: Any, dst_path: str, drive_type: str = "") -> tuple[bool, str]:
    """INV-52: 零吞错严格核验云盘目标路径是否真实消失（严禁调吞错的 resolve_fid_with_fallback）。"""
    clean = "/" + str(dst_path or "").strip().replace("\\", "/").strip("/")
    segs = [s for s in clean.strip("/").split("/") if s]
    if not segs:
        return False, "路径为空"
    prof = get_drive_scan_profile(drive_type or getattr(adapter, "DRIVE_TYPE", ""))
    cur_fid = str(prof.root_fid or "0")
    cur_path = ""
    for idx, seg in enumerate(segs):
        is_last = idx == len(segs) - 1
        try:
            entries = applier._list_entries(adapter, cur_fid, strict=True)
        except OSError as exc:
            return False, str(exc)
        matched_fid = ""
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ename = str(entry.get("file_name") or entry.get("server_filename") or entry.get("fileName") or entry.get("name") or "").strip()
            if ename == seg:
                if not any(entry.get(k) for k in ("fid", "fs_id", "file_id", "id")):
                    return False, "目录项缺少文件标识"
                matched_fid = str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "").strip()
                break
        if not matched_fid:
            return True, "confirmed_absent"
        if is_last:
            return False, "云端文件仍存在，非失联幽灵"
        cur_path = f"{cur_path}/{seg}"
        cur_fid = cur_path if prof.dir_id_mode == "path" else matched_fid
    return False, "云端文件仍存在"


def list_redundant_items(db: Session, *, page: int = 1, page_size: int = 20) -> dict[str, Any]:
    all_rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "organize_redundant", OperationLog.action == "move")
            .order_by(desc(OperationLog.id))
            .limit(2000)
        ).all()
    )
    sources_by_id = {int(s.id): s for s in db.scalars(select(MonitorSource)).all()}
    total = len(all_rows)
    start = (page - 1) * page_size
    page_rows = all_rows[start : start + page_size]
    items: list[dict[str, Any]] = []
    for row in page_rows:
        detail = _parse_log_detail(row)
        src = sources_by_id.get(int(detail["source_id"])) if detail.get("source_id") else None
        acc_name = str(detail.get("account_name") or (getattr(src, "account_name", "") if src else "") or "")
        items.append(
            {
                "id": int(row.id),
                "task_id": detail.get("task_id"),
                "source_id": detail.get("source_id"),
                "account_name": acc_name,
                "origin_name": detail.get("origin_name") or row.target_name or "",
                "src_path": detail.get("src_path") or "",
                "src_fid": detail.get("src_fid") or "",
                "dst_path": detail.get("dst_path") or "",
                "redundant_root": detail.get("redundant_root") or "/冗余",
                "size": int(detail.get("size") or 0),
                "restored": bool(detail.get("restored", False)),
                "purged": bool(detail.get("purged", False)),
                "purged_ghost": bool(detail.get("purged_ghost", False)),
                "summary": row.summary or "",
                "created_at": _iso_z(row.started_at),
            }
        )
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _require_storage(db, source, detail, account_name):
    db.refresh(source, attribute_names=["source_type", "account_name", "dir_path", "recursive"], with_for_update=True)
    account = None
    if source.source_type != "local":
        account = db.scalar(select(DriveAccount).where(DriveAccount.name == source.account_name)
                            .execution_options(populate_existing=True).with_for_update())
        if account is None or not account.enabled:
            raise ValueError("原网盘账号不可用，已保留文件")
    storage = _storage_identity(source, account.id if account else None)
    if (account_name != source.account_name or detail.get("account_name", account_name) != account_name
            or any(k not in detail or detail[k] != v for k, v in storage.items())
            or detail.get("storage_generation") != storage_generation(db, source, lock=True)):
        raise ValueError("冗余台账缺少原始存储身份或监控范围已更改，已保留文件")
    return account


def _require_cloud_identity(adapter, detail, dst_fid):
    saved = detail.get("object_identity")
    if not saved:
        raise ValueError("缺少移入时的网盘对象身份，已保留文件")
    current = cloud_move_receipt(adapter, detail["dst_path"], dst_fid)
    if current != saved or (detail.get("size") and detail["size"] != current.get("size")):
        raise ValueError("冗余文件身份已变化或无法核实，已保留文件")


def _restore_cloud_file(adapter, dst_fid, detail, src_path, orig_dir_fid, orig_name, log_id):
    directory, current = posixpath.split(detail["dst_path"])
    if current != orig_name:
        parent = applier.resolve_fid_with_fallback(adapter, directory)
        if not parent or any(applier._entry_name(e) == orig_name for e in applier._list_entries(adapter, parent, strict=True)):
            raise ValueError("冗余区内还原文件名已占用或无法确认")
    _require_cloud_identity(adapter, detail, dst_fid)
    move_fid = dst_fid
    if current != orig_name:
        reply = adapter.rename(dst_fid, orig_name)
        if not isinstance(reply, dict) or not accepted_code(reply.get("code")):
            raise ValueError("网盘未确认还原重命名")
        move_fid = applier._derive_renamed_fid(dst_fid, orig_name, reply.get("data"))
    response = adapter.move_files([move_fid], orig_dir_fid)
    if not isinstance(response, dict) or not accepted_code(response.get("code")):
        if current != orig_name:
            try:
                adapter.rename(move_fid, current)
            except Exception as exc:
                logger.warning("redundant restore rename rollback failed log_id=%s err=%s", log_id, exc)
        raise ValueError("网盘未确认还原移动")
    return applier.derive_moved_fid(move_fid, src_path, response)


def restore_redundant_item(db: Session, log_id: int) -> dict[str, Any]:
    row = db.get(OperationLog, int(log_id))
    if row is None or row.module != "organize_redundant" or row.action != "move":
        return {"ok": False, "error": "冗余台账记录不存在", "status_code": 404}
    detail = _parse_log_detail(row)
    if detail.get("restored"):
        return {"ok": False, "error": "该文件此前已还原", "status_code": 400}
    if detail.get("purged"):
        return {"ok": False, "error": "该文件已彻底清理，无法还原", "status_code": 400}

    src_path = str(detail.get("src_path") or "").strip()
    dst_path = str(detail.get("dst_path") or "").strip()
    source_id = detail.get("source_id")
    if not src_path or not dst_path:
        return {"ok": False, "error": "台账缺少源/目标路径信息", "status_code": 400}

    source = db.get(MonitorSource, int(source_id)) if source_id else None
    if source is None:
        return {"ok": False, "error": "关联监控源已不存在，无法自动还原", "status_code": 404}

    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
    from app.services.cache_freshness_coordinator import notify_mutation

    is_local_src = str(getattr(source, "source_type", "") or "").strip().lower() == "local"
    acc_name = str(getattr(source, "account_name", "") or "").strip()
    write_key = normalize_account_key(acc_name, is_local=is_local_src)
    if db.info.get("short_worker_reads"):
        db.commit()
    with acquire_account_write(
        write_key,
        paths=[dst_path, src_path],
        owner=f"redundant_restore:{log_id}",
        wait_seconds=60.0,
    ):
        from app.services.delete_protection import live_cache_fid
        try:
            db.refresh(row, with_for_update=True)
            if row.status != "success" or _parse_log_detail(row) != detail:
                raise ValueError("冗余台账已变化，请刷新后重试")
            account = _require_storage(db, source, detail, acc_name)
            if is_local_src != (account is None):
                raise ValueError("监控范围已更改")
            local_receipt = _owned_local(detail, dst_path) if is_local_src else None
            adapter = runner.get_source_adapter(db, source)
            if adapter is None:
                raise ValueError("网盘适配器不可用")
            drive = getattr(adapter, "DRIVE_TYPE", "")
            saved = str(detail.get("dst_fid") or "")
            if not is_local_src and (not saved or saved.startswith("/") and saved != dst_path):
                raise ValueError("原冗余文件标识缺失或路径不一致")
            dst_fid = dst_path if is_local_src else live_cache_fid(saved, dst_path, drive)
            if not is_local_src:
                _require_storage(db, source, detail, acc_name)  # Adapter initialization can commit.
                _require_cloud_identity(adapter, detail, dst_fid)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc), "status_code": 409}

        orig_dir = posixpath.dirname(src_path.replace("\\", "/")) or "/"
        orig_name = posixpath.basename(src_path.replace("\\", "/"))
        dir_cache: dict[str, str] = {}
        orig_dir_fid = applier.ensure_dir_path(adapter, orig_dir, dir_cache, create=True)
        if not orig_dir_fid:
            return {"ok": False, "error": f"无法确保原目录存在：{orig_dir}", "status_code": 400}

        existing_names = {applier._entry_name(e) for e in applier._list_entries(adapter, orig_dir_fid, strict=True)}
        if orig_name in existing_names:
            return {"ok": False, "error": f"原路径已存在同名文件，拒绝覆盖：{src_path}", "status_code": 409}

        try:
            if is_local_src:
                final_fid = move_local_with_receipt(dst_path, src_path, expected=local_receipt)["path"]
                dst_fid = applier._norm_compare_fid(dst_fid)
            else:
                _require_storage(db, source, detail, acc_name)
                final_fid = _restore_cloud_file(adapter, dst_fid, detail, src_path, orig_dir_fid, orig_name, log_id)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc), "status_code": 409}
        if not applier.verify_move_landed(adapter, orig_dir_fid, moved_fid=final_fid, expected_name=orig_name)[0]:
            return {"ok": False, "error": "还原目标尚未确认落盘", "status_code": 409}
        detail["restored_fid"] = final_fid
        if account is not None:
            from app.services.organize_records import invalidate_lsdir_cache_for_paths

            invalidate_lsdir_cache_for_paths(db, account_id=int(account.id), paths=[dst_path, src_path])
            dst_parent = posixpath.dirname(dst_path.replace("\\", "/")) or "/"
            notify_mutation(account, [orig_dir, dst_parent], write_through_done=False, invalidate_adapter_cache=True,
                            source=f"redundant_restore:{log_id}")

    from app.models.monitor_file_record import MonitorFileRecord
    from app.models.monitor_organize_override import MonitorOrganizeOverride
    from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid
    raw_dst_fid = str(dst_fid or "")
    detail_dst_fid = str(detail.get("dst_fid") or "")
    norm_dst_path = applier._norm_compare_fid(dst_path) if is_local_src else dst_path
    candidate_dst_fids = {
        f for f in (
            raw_dst_fid,
            compact_lsdir_cache_fid(raw_dst_fid, drive) if raw_dst_fid else "",
            detail_dst_fid,
            compact_lsdir_cache_fid(detail_dst_fid, drive) if detail_dst_fid else "",
            norm_dst_path,
            compact_lsdir_cache_fid(norm_dst_path, drive) if norm_dst_path else "",
        ) if f
    }
    final_fid = compact_lsdir_cache_fid(final_fid, drive)
    for record in db.scalars(select(MonitorFileRecord).where(
            MonitorFileRecord.source_id == source.id, MonitorFileRecord.fid.in_(candidate_dst_fids))):
        record.fid, record.dest_path = final_fid, src_path
        record.status = "pending"
    if detail.get("task_id"):
        for ov in db.scalars(select(MonitorOrganizeOverride).where(
                MonitorOrganizeOverride.task_id == detail["task_id"], MonitorOrganizeOverride.fid.in_(candidate_dst_fids))):
            ov.fid = final_fid
    if detail.get("plan_item_id"):
        from app.models.monitor_organize_run import MonitorOrganizePlanItem
        plan_item = db.get(MonitorOrganizePlanItem, detail["plan_item_id"])
        if plan_item and plan_item.fid in candidate_dst_fids:
            plan_item.fid = final_fid
    detail["restored"] = True
    detail["restored_at"] = _iso_z(datetime.now(timezone.utc))
    row.detail_json = json.dumps(detail, ensure_ascii=False)
    operation_logs.write_operation_log(
        db,
        module="organize_redundant",
        action="restore",
        status="success",
        trigger="manual",
        target_type="file",
        target_id=str(log_id),
        target_name=orig_name,
        summary=f"冗余文件已还原：{dst_path} → {src_path}",
        detail={"log_id": log_id, "src_path": src_path, "dst_path": dst_path},
    )
    db.flush()
    media_sync_hooks.sync_after_storage_mutation(
        db,
        storage_kind="local" if is_local_src else "cloud",
        account_id=int(account.id) if account is not None else None,
        touched_paths=[dst_path, src_path],
        trigger=f"redundant_restore:{log_id}",
        rebuild_strm=not is_local_src,
        refresh_media=True,
    )
    return {"ok": True, "restored_to": src_path, "fid": final_fid, "message": f"已还原至 {src_path}"}


def _owned_local(detail, dst_path):
    current = _local_identity(dst_path, detail.get("redundant_root"))
    expected = {field: detail.get(key) for key, field in _LOCAL_STAT_FIELDS.items()}
    expected["size"] = detail.get("size")
    if not current["st_ino"] or any(type(v) is not int or current[k] != v for k, v in expected.items()):
        raise ValueError("本地冗余文件大小或身份已变化，已保留文件")
    return current


def _purge_local(detail: dict, dst_path: str, cleanup_missing_ghosts: bool) -> None:
    try:
        current = _owned_local(detail, dst_path)
    except FileNotFoundError:
        if cleanup_missing_ghosts:
            return
        raise ValueError(f"本地冗余文件不存在（{dst_path}），如需销账请使用「清理失联幽灵台账」") from None
    if cleanup_missing_ghosts:
        raise ValueError("本地文件仍存在，非幽灵台账")
    # 同卷独占改名后再次核对身份才删除，避免误删检查后占用原路径的新文件。
    with local_adapter._quarantined_source(Path(dst_path), current):
        pass


def _trash_redundant_file(
    db: Session, account: DriveAccount, adapter: Any, detail: dict, dst_path: str, log_id: int, allow_permanent_delete: bool,
) -> None:
    dst_fid = str(detail.get("dst_fid") or "").strip()
    if not dst_fid or not dst_path:
        raise ValueError("冗余台账缺少网盘文件编号或路径，已停止删除")
    # 只按路径解析一个目标，保留原始 fid 供 check_selection 核对（含路径型 fid）。
    result = drive_trash.trash_drive_files(
        db, account_id=int(account.id), paths=[dst_path],
        selected_items=[{"fid": dst_fid, "path": dst_path}],
        dry_run=False, confirm=True, permanent=False, sync_strm_delete=False,
        require_safe_trash=not allow_permanent_delete, adapter_override=adapter,
        reason=f"冗余区清理(#{log_id})",
    )
    if not result.get("ok") or result.get("trashed_count") != 1:
        errors = result.get("errors") or []
        raise ValueError("; ".join(map(str, errors[:2])) or "云端删除数量异常")
    detail["purged_fid"] = result["targets"][0]["fid"]


def _purge_one_redundant_row(
    db: Session, *, row: OperationLog, detail: dict[str, Any], src: MonitorSource | None,
    acc_name: str, dst_path: str,
    allow_permanent_delete: bool, cleanup_missing_ghosts: bool,
) -> tuple[bool, str | None]:
    if src is None:
        return False, f"#{row.id}: 监控源不存在"
    try:
        acc_row = _require_storage(db, src, detail, acc_name)
        if acc_row is None:
            _purge_local(detail, dst_path, cleanup_missing_ghosts)
        else:
            adapter = runner.get_source_adapter(db, src)
            if adapter is None:
                return False, f"#{row.id}: 网盘适配器不可用，未执行删除"
            if db.info.get("short_worker_reads"):
                db.commit()
            if cleanup_missing_ghosts:
                absent, reason = _confirm_cloud_path_absent_strict(adapter, dst_path, str(acc_row.drive_type or ""))
                if not absent:
                    return False, f"#{row.id}: 拒绝销账（{reason}）"
            else:
                _trash_redundant_file(db, acc_row, adapter, detail, dst_path, row.id, allow_permanent_delete)
        if cleanup_missing_ghosts:
            detail["purged_ghost"] = True
        detail["purged"] = True
        detail["purged_at"] = _iso_z(datetime.now(timezone.utc))
        row.detail_json = json.dumps(detail, ensure_ascii=False)
        return True, None
    except Exception as exc:
        return False, f"#{row.id}: {exc}"


def purge_redundant_items(
    db: Session,
    *,
    keep_days: int = 30,
    dry_run: bool = True,
    item_ids: list[int] | None = None,
    allow_permanent_delete: bool = False,
    cleanup_missing_ghosts: bool = False,
) -> dict[str, Any]:
    if not dry_run and not cleanup_missing_ghosts:
        from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled

        assert_external_writes_enabled("冗余区清理")
    if item_ids is not None:
        clean_ids = [int(x) for x in item_ids if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
        if not clean_ids:
            return {
                "ok": True, "status": "success", "dry_run": bool(dry_run), "keep_days": int(keep_days),
                "candidates_count": 0, "total_bytes": 0, "purged": 0, "candidates": [], "errors": [],
                "message": "未选中任何冗余记录，已保守跳过",
            }
        query = _successful_moves().where(OperationLog.id.in_(clean_ids))
    else:
        query = _successful_moves().limit(2000)
    rows = db.scalars(query.order_by(OperationLog.id.asc())).all()

    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, int(keep_days)))
    sources_by_id = {int(s.id): s for s in db.scalars(select(MonitorSource)).all()}
    accounts_by_name = {str(a.name): a for a in db.scalars(select(DriveAccount)).all() if getattr(a, "name", None)}
    candidates: list[dict[str, Any]] = []
    purged = 0
    errors: list[str] = []

    for row in rows:
        detail = _parse_log_detail(row)
        if detail.get("restored") or detail.get("purged"):
            continue
        ts = row.started_at
        if item_ids is None and ts is not None:
            ts_utc = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            if keep_days > 0 and ts_utc > cutoff:
                continue
        dst_path = str(detail.get("dst_path") or "").strip()
        src = sources_by_id.get(int(detail["source_id"])) if detail.get("source_id") else None
        acc_name = str(detail.get("account_name") or (getattr(src, "account_name", "") if src else "") or "")
        candidates.append(
            {
                "id": int(row.id),
                "account_name": acc_name,
                "origin_name": str(detail.get("origin_name") or row.target_name or ""),
                "dst_path": dst_path,
                "size": int(detail.get("size") or 0),
                "created_at": _iso_z(ts),
            }
        )
        if dry_run:
            continue
        if db.info.get("short_worker_reads"):
            db.commit()
        ok_one, err_one = _purge_one_redundant_row(
            db, row=row, detail=detail, src=src, acc_name=acc_name, dst_path=dst_path,
            allow_permanent_delete=allow_permanent_delete,
            cleanup_missing_ghosts=cleanup_missing_ghosts,
        )
        if ok_one:
            purged += 1
        elif err_one:
            errors.append(err_one)

    status_str = "success" if not errors else ("partial" if purged > 0 else "failed")
    total_bytes = sum(int(c.get("size") or 0) for c in candidates)
    if not dry_run:
        operation_logs.write_operation_log(
            db,
            module="organize_redundant",
            action="purge_ghosts" if cleanup_missing_ghosts else "purge",
            status=status_str,
            trigger="manual",
            target_type="redundant",
            summary=f"{'清理失联幽灵台账' if cleanup_missing_ghosts else '清理冗余区'}（keep_days={keep_days}）：清理 {purged}/{len(candidates)} 个",
            detail={"keep_days": keep_days, "candidates": len(candidates), "purged": purged, "cleanup_missing_ghosts": bool(cleanup_missing_ghosts), "errors": errors[:10]},
        )
        db.flush()

    from app.services import delete_protection

    candidate_drive_types: list[str] = []
    permanent_drive_accounts: list[str] = []
    for c in candidates:
        cname = str(c.get("account_name") or "").strip()
        acc_c = accounts_by_name.get(cname)
        if acc_c is not None:
            dt_c = str(getattr(acc_c, "drive_type", "") or "").strip().lower()
            if dt_c:
                candidate_drive_types.append(dt_c)
                if delete_protection.resolve_delete_safety_meta([dt_c])["requires_permanent_confirm"] and cname not in permanent_drive_accounts:
                    permanent_drive_accounts.append(cname)
    safety_meta = delete_protection.resolve_delete_safety_meta(candidate_drive_types) if (candidate_drive_types and not cleanup_missing_ghosts) else {"requires_permanent_confirm": False}

    return {
        "ok": len(errors) == 0,
        "status": status_str,
        "dry_run": bool(dry_run),
        "keep_days": int(keep_days),
        "candidates_count": len(candidates),
        "total_bytes": total_bytes,
        "purged": purged,
        "requires_permanent_confirm": bool(safety_meta.get("requires_permanent_confirm")),
        "permanent_drive_accounts": permanent_drive_accounts,
        "candidates": candidates[:50],
        "errors": errors[:20],
        "message": (
            f"[预览] 找到 {len(candidates)} 个可清理的冗余文件（>{keep_days} 天）"
            if dry_run
            else (
                f"已清理 {purged}/{len(candidates)} 个冗余文件"
                if not errors
                else f"清理完成（成功 {purged}/{len(candidates)}，失败 {len(errors)}）"
            )
        ),
    }


__all__ = [
    "REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY",
    "get_account_redundant_settings",
    "get_effective_custom_redundant_root_for_account",
    "get_effective_custom_redundant_roots_map",
    "get_redundant_stats",
    "is_path_in_custom_redundant_root",
    "list_redundant_items",
    "load_account_redundant_settings_raw",
    "normalize_and_validate_custom_redundant_path",
    "parse_redundant_config",
    "purge_redundant_items",
    "resolve_effective_redundant_root",
    "restore_redundant_item",
    "save_account_redundant_settings",
    "validate_account_redundant_settings",
]
