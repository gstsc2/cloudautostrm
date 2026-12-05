"""F-059: 冗余区台账查询、一键还原与按保留期清理服务。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import posixpath
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.services import operation_logs
from app.services.monitor_organize import applier, runner

logger = logging.getLogger(__name__)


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

    return {
        "root": sorted(roots)[0] if roots else "/冗余",
        "roots": sorted(roots) or ["/冗余"],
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
    from app.models.drive_account import DriveAccount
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
                from app.models.drive_account import DriveAccount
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
    "get_redundant_stats",
    "list_redundant_items",
    "parse_redundant_config",
    "purge_redundant_items",
    "restore_redundant_item",
]
