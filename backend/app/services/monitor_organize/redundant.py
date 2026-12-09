"""F-059: 冗余区台账查询、一键还原与按保留期清理服务。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import posixpath
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.db.config_store import read_config_raw, write_config_raw
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.services import operation_logs
from app.services.monitor_organize import applier, runner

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
        db.scalars(select(DriveAccount).order_by(DriveAccount.priority.desc(), DriveAccount.id.asc())).all()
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


def get_redundant_stats(db: Session) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "organize_redundant", OperationLog.action == "move", OperationLog.status == "success")
            .order_by(desc(OperationLog.id))
            .limit(2000)
        ).all()
    )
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


def list_redundant_items(db: Session, *, page: int = 1, page_size: int = 20) -> dict[str, Any]:
    all_rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "organize_redundant", OperationLog.action == "move")
            .order_by(desc(OperationLog.id))
            .limit(2000)
        ).all()
    )
    total = len(all_rows)
    start = (page - 1) * page_size
    page_rows = all_rows[start : start + page_size]
    items: list[dict[str, Any]] = []
    for row in page_rows:
        detail = _parse_log_detail(row)
        items.append(
            {
                "id": int(row.id),
                "task_id": detail.get("task_id"),
                "source_id": detail.get("source_id"),
                "account_name": detail.get("account_name") or "",
                "origin_name": detail.get("origin_name") or row.target_name or "",
                "src_path": detail.get("src_path") or "",
                "src_fid": detail.get("src_fid") or "",
                "dst_path": detail.get("dst_path") or "",
                "redundant_root": detail.get("redundant_root") or "/冗余",
                "size": int(detail.get("size") or 0),
                "restored": bool(detail.get("restored", False)),
                "purged": bool(detail.get("purged", False)),
                "summary": row.summary or "",
                "created_at": row.started_at.isoformat() if row.started_at else None,
            }
        )
    return {"items": items, "total": total, "page": page, "page_size": page_size}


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

    adapter = runner.get_source_adapter(db, source)
    if adapter is None:
        return {"ok": False, "error": "网盘适配器不可用", "status_code": 400}

    # R2-24: 优先用台账记录的 dst_fid，再退回 path_to_fid + 逐层 ls_dir 兜底解析
    dst_fid = str(detail.get("dst_fid") or "").strip() or None
    resolved_by_path = applier.resolve_fid_with_fallback(adapter, dst_path)
    if resolved_by_path:
        dst_fid = resolved_by_path
    if not dst_fid:
        return {"ok": False, "error": f"冗余文件在目标位置不存在：{dst_path}", "status_code": 404}

    orig_dir = posixpath.dirname(src_path.replace("\\", "/")) or "/"
    orig_name = posixpath.basename(src_path.replace("\\", "/"))
    dir_cache: dict[str, str] = {}
    orig_dir_fid = applier.ensure_dir_path(adapter, orig_dir, dir_cache, create=True)
    if not orig_dir_fid:
        return {"ok": False, "error": f"无法确保原目录存在：{orig_dir}", "status_code": 400}

    existing_names = applier.list_dir_names(adapter, orig_dir_fid, only_files=True)
    if orig_name in existing_names:
        return {"ok": False, "error": f"原路径已存在同名文件，拒绝覆盖：{src_path}", "status_code": 409}

    move_fid = dst_fid
    cur_name = posixpath.basename(dst_path.replace("\\", "/"))
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
    from app.services.cache_freshness_coordinator import notify_mutation

    is_local_src = str(getattr(source, "source_type", "") or "").strip().lower() == "local"
    acc_name = str(getattr(source, "account_name", "") or "").strip()
    write_key = normalize_account_key(acc_name, is_local=is_local_src)
    mutated_ok = False
    with acquire_account_write(
        write_key,
        paths=[dst_path, src_path],
        owner=f"redundant_restore:{log_id}",
        wait_seconds=60.0,
    ):
        try:
            if orig_name and cur_name != orig_name:
                r_ren = adapter.rename(dst_fid, orig_name)
                data = r_ren.get("data") if isinstance(r_ren, dict) else None
                if isinstance(data, dict) and data.get("fid"):
                    move_fid = str(data["fid"])

            resp = adapter.move_files([move_fid], orig_dir_fid)
            code = resp.get("code") if isinstance(resp, dict) else None
            if code not in (None, 0):
                return {"ok": False, "error": f"还原移动失败：code={code}", "status_code": 400}
            mutated_ok = True
        finally:
            if mutated_ok and not is_local_src and acc_name:
                acc_row = db.scalars(select(DriveAccount).where(DriveAccount.name == acc_name)).first()
                if acc_row is not None:
                    dst_parent = posixpath.dirname(dst_path.replace("\\", "/")) or "/"
                    notify_mutation(
                        acc_row,
                        [orig_dir, dst_parent],
                        write_through_done=False,
                        invalidate_adapter_cache=True,
                        source=f"redundant_restore:{log_id}",
                    )

    detail["restored"] = True
    detail["restored_at"] = datetime.now(timezone.utc).isoformat()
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
    return {"ok": True, "restored_to": src_path, "message": f"已还原至 {src_path}"}


def purge_redundant_items(db: Session, *, keep_days: int = 30, dry_run: bool = True) -> dict[str, Any]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, int(keep_days)))
    rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "organize_redundant", OperationLog.action == "move", OperationLog.status == "success")
            .order_by(OperationLog.id.asc())
            .limit(2000)
        ).all()
    )
    candidates: list[dict[str, Any]] = []
    purged = 0
    errors: list[str] = []

    for row in rows:
        detail = _parse_log_detail(row)
        if detail.get("restored") or detail.get("purged"):
            continue
        ts = row.started_at
        if ts is not None:
            ts_utc = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            if keep_days > 0 and ts_utc > cutoff:
                continue
        dst_path = str(detail.get("dst_path") or "").strip()
        cand = {
            "id": int(row.id),
            "dst_path": dst_path,
            "size": int(detail.get("size") or 0),
            "created_at": ts.isoformat() if ts else None,
        }
        candidates.append(cand)
        if not dry_run:
            source_id = detail.get("source_id")
            source = db.get(MonitorSource, int(source_id)) if source_id else None
            if source is None:
                errors.append(f"#{row.id}: 监控源不存在")
                continue
            try:
                adapter = runner.get_source_adapter(db, source)
                if adapter is None:
                    errors.append(f"#{row.id}: 网盘适配器不可用，未执行删除")
                    continue
                delete_fn = getattr(adapter, "delete", None)
                if not callable(delete_fn):
                    errors.append(f"#{row.id}: 当前网盘适配器不支持删除操作，未标记已清理")
                    continue
                # R2-24: 严格校验 fid 存在且 delete 返回成功，绝不出现「文件还在却标已清理」假成功
                fid = applier.resolve_fid_with_fallback(adapter, dst_path) or str(detail.get("dst_fid") or "").strip() or None
                if not fid:
                    errors.append(f"#{row.id}: 无法在网盘解析冗余文件 fid（{dst_path}），未标记已清理")
                    continue
                from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
                from app.services.cache_freshness_coordinator import notify_mutation

                is_local_src = str(getattr(source, "source_type", "") or "").strip().lower() == "local"
                acc_name = str(getattr(source, "account_name", "") or "").strip()
                with acquire_account_write(
                    normalize_account_key(acc_name, is_local=is_local_src),
                    paths=[dst_path],
                    owner=f"redundant_purge:{row.id}",
                    wait_seconds=60.0,
                ):
                    resp = delete_fn([fid])
                    if isinstance(resp, dict):
                        code = resp.get("code")
                        if code not in (None, 0, "0"):
                            msg = resp.get("message") or resp.get("msg") or f"code={code}"
                            errors.append(f"#{row.id}: 网盘删除失败（{msg}）")
                            continue
                    elif resp is False:
                        errors.append(f"#{row.id}: 网盘删除返回失败")
                        continue
                    if not is_local_src and acc_name:
                        acc_row = db.scalars(select(DriveAccount).where(DriveAccount.name == acc_name)).first()
                        if acc_row is not None:
                            notify_mutation(
                                acc_row,
                                [posixpath.dirname(dst_path.replace("\\", "/")) or "/"],
                                write_through_done=False,
                                invalidate_adapter_cache=True,
                                source=f"redundant_purge:{row.id}",
                            )
                detail["purged"] = True
                detail["purged_fid"] = str(fid)
                detail["purged_at"] = datetime.now(timezone.utc).isoformat()
                row.detail_json = json.dumps(detail, ensure_ascii=False)
                purged += 1
            except Exception as exc:
                errors.append(f"#{row.id}: {exc}")

    if not dry_run:
        operation_logs.write_operation_log(
            db,
            module="organize_redundant",
            action="purge",
            status="success" if not errors else "partial",
            trigger="manual",
            target_type="redundant",
            summary=f"清理冗余区（keep_days={keep_days}）：清理 {purged}/{len(candidates)} 个",
            detail={"keep_days": keep_days, "candidates": len(candidates), "purged": purged, "errors": errors[:10]},
        )
        db.flush()

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "keep_days": int(keep_days),
        "candidates_count": len(candidates),
        "purged": purged,
        "candidates": candidates[:50],
        "errors": errors[:20],
        "message": (
            f"[预览] 找到 {len(candidates)} 个可清理的冗余文件（>{keep_days} 天）"
            if dry_run
            else f"已清理 {purged}/{len(candidates)} 个冗余文件"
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
