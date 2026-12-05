"""库内重整批次历史查询与安全回滚。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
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
    _call_drive_write_with_backoff,
)
from app.services.monitor_organize import applier

logger = logging.getLogger(__name__)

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
    detail = operation_logs.safe_load_detail_json(row.detail_json)
    return {
        "batch_id": int(row.id),
        "action": row.action,
        "status": row.status,
        "summary": row.summary or "",
        "created_at": row.started_at.isoformat() if row.started_at else None,
        **detail,
    }


def rollback_library_repair(db: Session, batch_id: int, *, refresh_strm: bool = True, adapter_override: Any = None) -> dict[str, Any]:
    """F-062 回滚：按批次记录逆序将文件还原回原路径。"""
    from app.core.errors import bad_request, not_found

    row = db.get(OperationLog, int(batch_id))
    if row is None or row.module != "library_repair" or row.action != "apply":
        raise not_found("LIBRARY_REPAIR_RUN_NOT_FOUND", "重整执行批次不存在")
    detail = operation_logs.safe_load_detail_json(row.detail_json)
    if detail.get("_corrupted"):
        raise bad_request("LIBRARY_REPAIR_LOG_CORRUPTED", "该历史重整批次日志已损坏，无法自动回滚")
    if detail.get("rolled_back"):
        raise bad_request("LIBRARY_REPAIR_ALREADY_ROLLED_BACK", "该重整批次此前已回滚")
    records = list(detail.get("records") or [])
    if not records:
        return {"ok": True, "batch_id": batch_id, "restored": 0, "failed": 0, "errors": []}

    if adapter_override is not None:
        adapter = adapter_override
    else:
        _, adapter = _pick_account_and_adapter(db, account_id=detail.get("account_id"), account_name=detail.get("account_name"))

    restored = 0
    failed = 0
    errors: list[str] = []
    dir_cache: dict[str, str] = {}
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
        fid = str(rec.get("dst_fid") or rec.get("src_fid") or "").strip() or applier.resolve_fid_with_fallback(adapter, dst_path)
        if not fid:
            failed += 1
            consecutive_failures += 1
            errors.append(f"找不到待回滚文件：{dst_path}")
            continue
        orig_dir = posixpath.dirname(src_path)
        orig_name = posixpath.basename(src_path)
        cur_dir = posixpath.dirname(dst_path)
        cur_name = posixpath.basename(dst_path)
        try:
            orig_dir_fid = applier.ensure_dir_path(adapter, orig_dir, dir_cache, create=True)
            if not orig_dir_fid:
                raise RuntimeError(f"无法恢复原目录：{orig_dir}")
            cur_fid = fid
            if cur_name != orig_name:
                r_ren = _call_drive_write_with_backoff(adapter.rename, cur_fid, orig_name)
                if isinstance(r_ren, dict) and r_ren.get("code") not in (None, 0, "0"):
                    raise RuntimeError(f"rename code={r_ren.get('code')} msg={r_ren.get('message') or ''}")
                rdata = r_ren.get("data") if isinstance(r_ren, dict) else None
                if isinstance(rdata, dict) and rdata.get("fid"):
                    cur_fid = str(rdata["fid"])
            if cur_dir != orig_dir:
                r_mv = _call_drive_write_with_backoff(adapter.move_files, [cur_fid], orig_dir_fid)
                if isinstance(r_mv, dict) and r_mv.get("code") not in (None, 0, "0"):
                    raise RuntimeError(f"move_files code={r_mv.get('code')}")
            restored += 1
            ops_done += 1
            consecutive_failures = 0
            db.commit()
        except Exception as exc:
            failed += 1
            ops_done += 1
            consecutive_failures += 1
            errors.append(f"{dst_path} → {src_path}: {exc}")

    detail["rolled_back"] = (failed == 0) and (not circuit_broken)
    detail["rolled_back_at"] = datetime.now(timezone.utc).isoformat()
    row.detail_json = json.dumps(detail, ensure_ascii=False)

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
