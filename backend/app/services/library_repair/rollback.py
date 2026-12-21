"""库内重整批次历史查询与安全回滚。"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import posixpath
import random
import time
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models.operation_log import OperationLog
from app.services import operation_logs
from app.services.library_repair.helpers import (
    _norm_root,
    _pick_account_and_adapter,
    _refresh_cache_and_rebuild_strm,
)
from app.services.library_repair.jobs_store import (
    _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT,
    _DEFAULT_WRITE_PACING,
    _DRIVE_WRITE_PACING,
)
from app.services.monitor_organize import applier, local_adapter
from app.services.monitor_organize.execution_boundary import provider_file_identity


def list_repair_runs(db: Session, *, limit: int = 30) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "library_repair", OperationLog.action.in_(("apply", "rollback")))
            .order_by(desc(OperationLog.id))
            .limit(max(1, min(int(limit or 30), 200)))
        ).all()
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        detail = operation_logs.safe_load_detail_json(row.detail_json)
        out.append(
            {
                "batch_id": int(row.id),
                "action": row.action,
                "status": row.status,
                "root": detail.get("root") or row.target_name or "/媒体库",
                "account_name": detail.get("account_name") or "",
                "moved": int(detail.get("moved") or 0),
                "renamed": int(detail.get("renamed") or 0),
                "skipped": int(detail.get("skipped") or 0),
                "failed": int(detail.get("failed") or 0),
                "summary": row.summary or "",
                "rolled_back": bool(detail.get("rolled_back", False)),
                "created_at": row.started_at.isoformat() if row.started_at else None,
            }
        )
    return out


def get_repair_run_detail(db: Session, batch_id: int) -> dict[str, Any]:
    from app.core.errors import not_found

    row = db.get(OperationLog, int(batch_id))
    if row is None or row.module != "library_repair":
        raise not_found("LIBRARY_REPAIR_RUN_NOT_FOUND", "重整批次不存在")
    detail = _ledger(row) if row.action == "apply" else operation_logs.safe_load_detail_json(row.detail_json)
    return {
        "batch_id": int(row.id),
        "action": row.action,
        "status": row.status,
        "summary": row.summary or "",
        "created_at": row.started_at.isoformat() if row.started_at else None,
        **detail,
    }


def _is_applied_mutation(record: Any) -> bool:
    # 旧批次用 moved 表示已执行的移动，当前批次统一记为 applied。
    if not isinstance(record, dict) or record.get("status") not in ("applied", "moved"):
        return False
    if record.get("action") not in (None, "rename_only", "move", "merge"):
        return False
    src, dst = record.get("src_path"), record.get("dst_path")
    return all(isinstance(p, str) and p.strip() for p in (src, dst)) and _norm_root(src) != _norm_root(dst)


def _ledger(row):
    from app.core.errors import bad_request

    try:
        detail = operation_logs.read_repair_detail(row)
        mutations = [r for r in detail["records"] if _is_applied_mutation(r)]
        expected = detail.get("mutation_count")
        if expected is not None and (type(expected) is not int or expected != len(mutations)):
            raise ValueError("缺少已执行的操作")
        verified = sum(int(detail.get(k) or 0) for k in ("moved", "renamed"))
        if "receipt_sha256" not in detail and "moved" in detail and verified != len(mutations):
            raise ValueError("历史批次的操作数量与记录不符")
        if verified > len(mutations) or any(
            isinstance(r, dict) and r.get("status") in ("applied", "moved")
            and r.get("action") != "scrape_only" and not _is_applied_mutation(r) for r in detail["records"]
        ):
            raise ValueError("已执行的操作与记录不符")
        return detail
    except (TypeError, ValueError) as exc:
        raise bad_request("LIBRARY_REPAIR_LOG_CORRUPTED", "重整批次记录不完整或已损坏，无法自动回滚") from exc


def _exclusive_write(adapter, operation):
    """A listing alone cannot prevent a concurrent creator from losing its file."""
    exclusive = getattr(adapter, operation + "_no_replace", None)
    if callable(exclusive):
        return exclusive
    method = getattr(adapter, operation, None)
    if (isinstance(adapter, local_adapter.LocalAdapter)
            and getattr(method, "__func__", None) is getattr(local_adapter.LocalAdapter, operation)):
        return method  # Both LocalAdapter primitives use move_no_replace.
    raise RuntimeError("网盘不支持原子无覆盖操作，已停止自动还原")


def _require_vacant(adapter, parent, name):
    if not parent or any(applier._entry_name(e) == name for e in applier._list_entries(adapter, parent, strict=True)):
        raise RuntimeError(f"还原路径已占用或无法确认：{name}")


class _ProgressError(RuntimeError):
    """Do not issue further writes after losing the rollback checkpoint."""


def _checkpoint(db, row, detail, record, path, fid, step):
    record["rollback"] = dict(path=path, fid=fid, step=step)
    try:
        operation_logs.store_repair_detail(row, detail)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise _ProgressError("无法保存回滚进度，已停止操作，请核对文件") from exc


def _verify_file(adapter, record, path, fid):
    saved = record.get("object_identity")
    if not saved or provider_file_identity(adapter, path, fid) != saved:
        raise RuntimeError("文件身份已变化或无法核实，已停止还原")


def _restore_record(db, row, detail, record, adapter):
    src = _norm_root(record["src_path"])
    original_dir, name = posixpath.split(src)
    progress = record.get("rollback") or {}
    path = _norm_root(progress.get("path") or record["dst_path"])
    fid = progress.get("fid") or record.get("dst_fid")
    current_dir, current_name = posixpath.split(path)
    _verify_file(adapter, record, path, fid)
    if path == src:
        # The final write committed before verification was interrupted.
        return

    rename = _exclusive_write(adapter, "rename") if current_name != name else None
    move = _exclusive_write(adapter, "move_files") if current_dir != original_dir else None
    destination = applier.ensure_dir_path(adapter, original_dir, {}, create=True)
    _require_vacant(adapter, destination, name)
    if rename:
        if move:
            _require_vacant(adapter, applier.resolve_fid_with_fallback(adapter, current_dir), name)
        _verify_file(adapter, record, path, fid)
        reply = rename(fid, name)
        if not isinstance(reply, dict) or reply.get("code") is None or not applier.accepted_code(reply["code"]):
            raise RuntimeError("网盘未确认还原文件名")
        fid = applier._derive_renamed_fid(fid, name, reply.get("data"))
        path = posixpath.join(current_dir, name)
        _checkpoint(db, row, detail, record, path, fid, "renamed")

    if move:
        # Never automatically retry an ambiguous provider response against a path FID.
        _require_vacant(adapter, destination, name)
        _verify_file(adapter, record, path, fid)
        reply = move([fid], destination)
        if not isinstance(reply, dict) or reply.get("code") is None or not applier.accepted_code(reply["code"]):
            raise RuntimeError("网盘未确认还原文件")
        fid = applier.derive_moved_fid(fid, src, reply)
        _checkpoint(db, row, detail, record, src, fid, "moved")
    _verify_file(adapter, record, src, fid)


def rollback_library_repair(db: Session, batch_id: int, *, refresh_strm: bool = True, adapter_override: Any = None) -> dict[str, Any]:
    """F-062 回滚：按批次记录逆序将文件还原回原路径。"""
    from app.core.errors import bad_request, not_found

    db.flush()
    row = db.get(OperationLog, int(batch_id), populate_existing=True)
    if row is None or row.module != "library_repair" or row.action != "apply":
        raise not_found("LIBRARY_REPAIR_RUN_NOT_FOUND", "重整执行批次不存在")
    header = operation_logs.safe_load_detail_json(row.detail_json)
    if header.get("dry_run") is True:
        raise bad_request("LIBRARY_REPAIR_NO_ACTION", "预览批次未执行文件变更，无法回滚")
    detail = _ledger(row)
    if row.status == "running" or detail.get("dry_run"):
        raise bad_request("LIBRARY_REPAIR_NO_ACTION", "批次尚未结束或仅为预览，无法自动回滚")
    if detail.get("rolled_back"):
        raise bad_request("LIBRARY_REPAIR_ALREADY_ROLLED_BACK", "该重整批次此前已回滚")
    records = [rec for rec in detail.get("records") or [] if _is_applied_mutation(rec)]
    if not records:
        return {"ok": True, "batch_id": batch_id, "restored": 0, "failed": 0, "errors": []}

    if adapter_override is not None:
        adapter = adapter_override
    else:
        _, adapter = _pick_account_and_adapter(db, account_id=detail.get("account_id"), account_name=detail.get("account_name"))

    restored = 0
    errors: list[str] = []
    drive_type = str(detail.get("drive_type") or getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    pace_range = _DRIVE_WRITE_PACING.get(drive_type, _DEFAULT_WRITE_PACING)
    consecutive_failures = 0
    circuit_broken = False
    ops_done = 0

    for rec in reversed(records):
        if consecutive_failures >= _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT:
            circuit_broken = True
            errors.append(
                f"连续回滚失败达 {_CONSECUTIVE_FAILURE_CIRCUIT_LIMIT} 次，已触发风控熔断中止剩余项"
            )
            break
        if ops_done > 0 and os.getenv("XXM_TESTING") != "1":
            time.sleep(random.uniform(*pace_range))
        src_path = _norm_root(rec.get("src_path") or "")
        dst_path = _norm_root(rec.get("dst_path") or "")
        try:
            _restore_record(db, row, detail, rec, adapter)
            restored += 1
            ops_done += 1
            consecutive_failures = 0
        except _ProgressError:
            raise
        except Exception as exc:
            ops_done += 1
            consecutive_failures += 1
            errors.append(f"{dst_path} → {src_path}: {exc}")

    failed = len(records) - restored
    detail["rolled_back"] = not failed and not circuit_broken
    detail["rolled_back_at"] = datetime.now(timezone.utc).isoformat()
    operation_logs.store_repair_detail(row, detail)

    strm_result: dict[str, Any] = {}
    if refresh_strm and restored > 0:
        try:
            strm_result = _refresh_cache_and_rebuild_strm(
                db,
                account_id=detail.get("account_id"),
                root_norm=_norm_root(detail.get("root") or "/媒体库"),
                trigger="library_repair_rollback",
                adapter_override=adapter_override,
            )
        except Exception as exc:
            strm_result = {"ok": False, "error": str(exc)}

    operation_logs.write_operation_log(
        db,
        module="library_repair",
        action="rollback",
        status="success" if failed == 0 else "partial",
        trigger="manual",
        target_type="library",
        target_id=str(batch_id),
        target_name=str(detail.get("root") or "/媒体库"),
        summary=f"库内重整回滚 #{batch_id}：还原 {restored} / 失败 {failed}",
        detail={"source_batch_id": batch_id, "restored": restored, "failed": failed, "errors": errors[:20], "strm": strm_result},
    )
    db.commit()
    return {"ok": failed == 0, "batch_id": batch_id, "restored": restored, "failed": failed, "errors": errors[:20], "strm": strm_result}
