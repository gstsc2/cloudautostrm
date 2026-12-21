from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource

logger = logging.getLogger(__name__)


def normalize_cloud_path(raw: str | None) -> str:
    """规范化网盘路径：统一 `/` 分隔、折叠重复斜杠并剔除 `.` / `..` 穿越段。"""
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    raw_parts = [seg.strip() for seg in text.split("/") if seg.strip()]
    clean_parts: list[str] = []
    for seg in raw_parts:
        if seg == ".":
            continue
        if seg == "..":
            if clean_parts:
                clean_parts.pop()
            continue
        clean_parts.append(seg)
    if not clean_parts:
        return "/"
    return "/" + "/".join(clean_parts)


def is_cloud_path_within(path: str | None, root: str | None) -> bool:
    """判断规范化后的网盘路径是否严格位于受管根目录下（含根目录本身）。"""
    norm_path = normalize_cloud_path(path)
    norm_root = normalize_cloud_path(root)
    if not norm_path or not norm_root or norm_root == "/":
        return False
    return norm_path == norm_root or norm_path.startswith(norm_root + "/")


def _strip_prefix_segments(path: str, prefix: str) -> str | None:
    norm_path = normalize_cloud_path(path)
    norm_prefix = normalize_cloud_path(prefix)
    if not norm_path or not norm_prefix or norm_prefix == "/":
        return None
    if norm_path == norm_prefix:
        return ""
    if norm_path.startswith(norm_prefix + "/"):
        return norm_path[len(norm_prefix) + 1 :]
    return None


def _parse_task_extra(task: Any) -> dict[str, Any]:
    raw = getattr(task, "extra_json", None)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError) as exc:
        logger.debug("savepath_reanchor parse extra_json skipped: %s", exc)
        return {}


def _account_config_dir(acc: DriveAccount, key: str) -> str:
    cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
    if not isinstance(cfg, dict):
        return ""
    p = normalize_cloud_path(str(cfg.get(key) or ""))
    return p if p and p != "/" else ""


def _ordered_enabled_accounts(db: Session, *, drive_type: str | None = None) -> list[DriveAccount]:
    stmt = select(DriveAccount).where(DriveAccount.enabled.is_(True))
    dt_norm = str(drive_type or "").strip().lower()
    if dt_norm:
        stmt = stmt.where(DriveAccount.drive_type == dt_norm)
    stmt = stmt.order_by(
        DriveAccount.priority.asc(),
        DriveAccount.is_default.desc(),
        DriveAccount.id.asc(),
    )
    return list(db.execute(stmt).scalars().all())


def find_account_managed_root(
    db: Session,
    *,
    account_name: str | None = None,
    drive_type: str | None = None,
    mode: str = "transfer",
    strict_account: bool = False,
) -> tuple[str, str]:
    """查询目标账号/网盘的受管根目录（`mode='transfer'` 或 `'library'`）。"""
    mode_norm = "library" if str(mode or "").strip().lower() == "library" else "transfer"
    dt_norm = str(drive_type or "").strip().lower()
    if dt_norm == "189":
        dt_norm = "cloud189"
    acc_name = str(account_name or "").strip()

    target_acc: DriveAccount | None = None
    if acc_name:
        cand = db.execute(select(DriveAccount).where(DriveAccount.name == acc_name)).scalars().first()
        if cand is not None:
            cand_dt = str(cand.drive_type or "").strip().lower()
            if not dt_norm or cand_dt == dt_norm:
                target_acc = cand
                if not dt_norm:
                    dt_norm = cand_dt

    # 自动故障切换只能使用指定账号自己的根，不能借同盘其他账号的路径。
    same_type_accounts = [] if strict_account else _ordered_enabled_accounts(db, drive_type=dt_norm or None)
    if target_acc is None and same_type_accounts:
        target_acc = same_type_accounts[0]

    sources = list(
        db.execute(
            select(MonitorSource)
            .where(MonitorSource.source_type == "account", MonitorSource.enabled.is_(True))
            .order_by(MonitorSource.id.asc())
        )
        .scalars()
        .all()
    )

    if mode_norm == "transfer":
        if target_acc is not None:
            p = _account_config_dir(target_acc, "default_transfer_dir")
            if p:
                return p, f"{target_acc.name} 默认转存目录"
            for s in sources:
                if str(s.account_name or "").strip() == str(target_acc.name or "").strip():
                    sp = normalize_cloud_path(s.dir_path)
                    if sp and sp != "/":
                        return sp, f"{target_acc.name} 监控源目录"
        for a in same_type_accounts:
            p = _account_config_dir(a, "default_transfer_dir")
            if p:
                return p, f"{a.name} 默认转存目录"
        same_names = {str(a.name or "").strip() for a in same_type_accounts}
        for s in sources:
            if str(s.account_name or "").strip() in same_names:
                sp = normalize_cloud_path(s.dir_path)
                if sp and sp != "/":
                    return sp, f"{s.account_name} 监控源目录"
        return "", ""

    jobs = list(
        db.execute(
            select(MonitorOrganizeTask)
            .where(MonitorOrganizeTask.enabled.is_(True))
            .order_by(MonitorOrganizeTask.id.asc())
        )
        .scalars()
        .all()
    )
    source_by_id = {int(s.id): s for s in sources}

    if target_acc is not None:
        p = _account_config_dir(target_acc, "default_library_root")
        if p:
            return p, f"{target_acc.name} 默认媒体库"
        tname = str(target_acc.name or "").strip()
        for j in jobs:
            s = source_by_id.get(int(j.source_id))
            if s is not None and str(s.account_name or "").strip() == tname:
                tr = normalize_cloud_path(j.target_root)
                if tr and tr != "/":
                    return tr, f"{tname} 监控目标库"
    for a in same_type_accounts:
        p = _account_config_dir(a, "default_library_root")
        if p:
            return p, f"{a.name} 默认媒体库"
    same_names = {str(a.name or "").strip() for a in same_type_accounts}
    for j in jobs:
        s = source_by_id.get(int(j.source_id))
        if s is not None and str(s.account_name or "").strip() in same_names:
            tr = normalize_cloud_path(j.target_root)
            if tr and tr != "/":
                return tr, f"{s.account_name} 监控目标库"
    return "", ""


def collect_other_drive_managed_roots(
    db: Session,
    *,
    exclude_drive_type: str,
    mode: str = "transfer",
) -> list[str]:
    """收集其他网盘的受管根目录，供历史/无 savepath_auto 任务的保守跨盘重锚使用。"""
    ex_dt = str(exclude_drive_type or "").strip().lower()
    if ex_dt == "189":
        ex_dt = "cloud189"
    mode_norm = "library" if str(mode or "").strip().lower() == "library" else "transfer"
    accounts = _ordered_enabled_accounts(db)
    other_accounts = [a for a in accounts if str(a.drive_type or "").strip().lower() != ex_dt]
    roots: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        p = normalize_cloud_path(raw)
        if p and p != "/" and p not in seen:
            seen.add(p)
            roots.append(p)

    other_names = {str(a.name or "").strip() for a in other_accounts}
    if mode_norm == "transfer":
        for a in other_accounts:
            _add(_account_config_dir(a, "default_transfer_dir"))
        sources = (
            db.execute(
                select(MonitorSource).where(
                    MonitorSource.source_type == "account",
                    MonitorSource.enabled.is_(True),
                )
            )
            .scalars()
            .all()
        )
        for s in sources:
            if str(s.account_name or "").strip() in other_names:
                _add(s.dir_path)
    else:
        for a in other_accounts:
            _add(_account_config_dir(a, "default_library_root"))
        sources = (
            db.execute(
                select(MonitorSource).where(
                    MonitorSource.source_type == "account",
                    MonitorSource.enabled.is_(True),
                )
            )
            .scalars()
            .all()
        )
        source_by_id = {int(s.id): s for s in sources}
        jobs = (
            db.execute(select(MonitorOrganizeTask).where(MonitorOrganizeTask.enabled.is_(True)))
            .scalars()
            .all()
        )
        for j in jobs:
            s = source_by_id.get(int(j.source_id))
            if s is not None and str(s.account_name or "").strip() in other_names:
                _add(j.target_root)

    # 长前缀优先匹配，防止 `/a` 抢先截断 `/a/b`
    roots.sort(key=lambda x: (-len(x), x))
    return roots


def reanchor_blocked(path, meta) -> bool:
    if not isinstance(meta, dict):
        return False
    applied = str(meta.get("applied_path") or "").strip()
    relative = str(meta.get("relative_subpath") or "").replace("\\", "/")
    return (meta.get("user_customized") is True
            or bool(applied and normalize_cloud_path(applied) != normalize_cloud_path(path))
            or any(part.strip() == ".." for part in relative.split("/")))


def compute_reanchored_savepath(
    *,
    current_savepath: str,
    savepath_auto: dict[str, Any] | None,
    target_drive_type: str,
    target_root: str,
    known_other_roots: list[str] | tuple[str, ...] = (),
) -> tuple[str, dict[str, Any] | None, str | None]:
    """纯函数：在满足不变量的前提下把跨盘切换后的保存路径重锚到目标网盘受管根下。

    不变量：
    1. 若 `savepath_auto.user_customized == True` 或用户已手改路径（`current != applied_path`），绝不覆写；
    2. 若 `target_root` 为空或为 `/`，绝不改动；
    3. 发生重锚时，结果路径必严格满足 `is_cloud_path_within(new_path, target_root)`。
    """
    norm_cur = normalize_cloud_path(current_savepath)
    norm_target = normalize_cloud_path(target_root)
    dt_norm = str(target_drive_type or "").strip().lower()
    meta = dict(savepath_auto) if isinstance(savepath_auto, dict) else None

    if not norm_cur or not norm_target or norm_target == "/":
        return norm_cur or current_savepath, meta, None

    if reanchor_blocked(norm_cur, meta):
        return norm_cur, meta, None

    # 根目录本身对应空相对路径。先处理嵌套根，避免误判为已在目标目录。
    previous = normalize_cloud_path((meta or {}).get("managed_root"))
    if norm_cur != "/" and (norm_cur == previous or any(
            norm_cur == normalize_cloud_path(r) for r in known_other_roots)):
        updated = {**(meta or {}), "drive_type": dt_norm, "managed_root": norm_target,
                   "relative_subpath": "", "applied_path": norm_target, "user_customized": False}
        updated.setdefault("mode", "transfer")
        return norm_target, updated, "cross_drive_reanchor:root" if norm_target != norm_cur else None

    # 已处于目标网盘受管根内，无需搬动
    if is_cloud_path_within(norm_cur, norm_target):
        if meta is not None:
            updated = dict(meta)
            if dt_norm:
                updated["drive_type"] = dt_norm
            updated["managed_root"] = norm_target
            updated["applied_path"] = norm_cur
            rel = _strip_prefix_segments(norm_cur, norm_target)
            if rel is not None:
                updated["relative_subpath"] = rel
            return norm_cur, updated, None
        return norm_cur, meta, None

    # 路径 A：显式 savepath_auto 元数据（前端推荐路径写入）
    if meta is not None:
        rel = str(meta.get("relative_subpath") or "").strip().replace("\\", "/").strip("/")
        if not rel:
            old_root = normalize_cloud_path(str(meta.get("managed_root") or ""))
            stripped = _strip_prefix_segments(norm_cur, old_root) if old_root else None
            rel = stripped or ""
        # 防御 rel 内藏 `..`
        clean_rel_parts = [p for p in rel.split("/") if p and p not in (".", "..")]
        clean_rel = "/".join(clean_rel_parts)
        if not clean_rel:
            return norm_cur, meta, None

        new_path = normalize_cloud_path(f"{norm_target}/{clean_rel}")
        old_dt = str(meta.get("drive_type") or "").strip().lower() or "auto"
        updated = dict(meta)
        updated["drive_type"] = dt_norm or old_dt
        updated["managed_root"] = norm_target
        updated["relative_subpath"] = clean_rel
        updated["applied_path"] = new_path
        updated["user_customized"] = False
        return new_path, updated, f"cross_drive_reanchor:{old_dt}->{dt_norm or 'unknown'}"

    # 路径 B：兼容旧任务/API 任务——仅当当前路径明确挂在其他网盘的受管根下时重锚
    ordered_others = sorted(
        {normalize_cloud_path(r) for r in known_other_roots if normalize_cloud_path(r) not in ("", "/")},
        key=lambda x: (-len(x), x),
    )
    for other_root in ordered_others:
        rel = _strip_prefix_segments(norm_cur, other_root)
        if rel:
            new_path = normalize_cloud_path(f"{norm_target}/{rel}")
            new_meta = {
                "mode": "transfer",
                "drive_type": dt_norm,
                "managed_root": norm_target,
                "relative_subpath": rel,
                "applied_path": new_path,
                "user_customized": False,
            }
            return new_path, new_meta, f"legacy_root_reanchor:{other_root}->{norm_target}"

    return norm_cur, meta, None


def reanchor_task_savepath_for_drive(
    db: Session,
    task: Any,
    *,
    target_drive_type: str,
    target_account_name: str | None = None,
) -> tuple[bool, str, str]:
    """在自动搜源/零链接回填命中目标网盘后，按同模式重锚任务保存路径（不动用户手改自定义路径）。"""
    dt_norm = str(target_drive_type or "").strip().lower()
    if dt_norm == "189":
        dt_norm = "cloud189"
    current_savepath = str(getattr(task, "savepath", "") or "").strip()
    if not dt_norm or not current_savepath:
        return False, current_savepath, ""

    extra = _parse_task_extra(task)
    raw_meta = extra.get("savepath_auto")
    savepath_auto = raw_meta if isinstance(raw_meta, dict) else None
    if savepath_auto is not None and savepath_auto.get("user_customized") is True:
        return False, current_savepath, ""

    mode = "library" if str((savepath_auto or {}).get("mode") or "").strip().lower() == "library" else "transfer"
    target_root, _source = find_account_managed_root(
        db,
        account_name=target_account_name,
        drive_type=dt_norm,
        mode=mode,
    )
    if not target_root:
        return False, current_savepath, ""

    known_other_roots = (
        collect_other_drive_managed_roots(db, exclude_drive_type=dt_norm, mode=mode)
        if savepath_auto is None
        else []
    )
    new_path, updated_meta, reason = compute_reanchored_savepath(
        current_savepath=current_savepath,
        savepath_auto=savepath_auto,
        target_drive_type=dt_norm,
        target_root=target_root,
        known_other_roots=known_other_roots,
    )
    if not reason or new_path == normalize_cloud_path(current_savepath):
        if updated_meta is not None and updated_meta != savepath_auto:
            extra["savepath_auto"] = updated_meta
            task.extra_json = json.dumps(extra, ensure_ascii=False)
        return False, current_savepath, ""

    task.savepath = new_path
    if updated_meta is not None:
        extra["savepath_auto"] = updated_meta
        task.extra_json = json.dumps(extra, ensure_ascii=False)
    logger.info(
        "[savepath_reanchor] task_id=%s drive=%s old=%s new=%s reason=%s",
        getattr(task, "id", None),
        dt_norm,
        current_savepath,
        new_path,
        reason,
    )
    return True, new_path, reason
