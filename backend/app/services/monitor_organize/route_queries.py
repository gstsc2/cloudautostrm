"""监控整理路由专用数据库查询辅助服务。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, noload

from app.models.category_rule import CategoryRule
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_override import MonitorOrganizeOverride
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource


def get_drive_type_by_account_name(db: Session, account_name: str) -> str | None:
    if not account_name:
        return None
    return db.execute(select(DriveAccount.drive_type).where(DriveAccount.name == account_name)).scalar_one_or_none()


def list_drive_type_map(db: Session) -> dict[str, str]:
    return {
        str(n): str(dt)
        for n, dt in db.execute(select(DriveAccount.name, DriveAccount.drive_type)).all()
        if n
    }


def get_drive_account_by_name(db: Session, account_name: str) -> DriveAccount | None:
    if not account_name:
        return None
    return db.execute(select(DriveAccount).where(DriveAccount.name == account_name)).scalars().first()


def list_monitor_sources(db: Session) -> list[MonitorSource]:
    return list(db.scalars(select(MonitorSource).options(noload("*")).order_by(MonitorSource.id.asc())).all())


def list_monitor_organize_tasks(db: Session) -> list[MonitorOrganizeTask]:
    return list(db.scalars(select(MonitorOrganizeTask).options(noload("*")).order_by(MonitorOrganizeTask.id.asc())).all())


def latest_successful_dry_run(db: Session, task_id: int) -> MonitorOrganizeRun | None:
    return db.scalars(
        select(MonitorOrganizeRun)
        .where(
            MonitorOrganizeRun.task_id == int(task_id),
            MonitorOrganizeRun.mode == "dry_run",
            MonitorOrganizeRun.status.in_(("success", "partial")),
        )
        .order_by(MonitorOrganizeRun.id.desc())
        .limit(1)
    ).first()


def list_task_runs(db: Session, task_id: int, *, limit: int) -> list[MonitorOrganizeRun]:
    return list(
        db.scalars(
            select(MonitorOrganizeRun)
            .options(noload(MonitorOrganizeRun.items))
            .where(MonitorOrganizeRun.task_id == int(task_id))
            .order_by(MonitorOrganizeRun.id.desc())
            .limit(int(limit))
        ).all()
    )


def list_task_overrides(db: Session, task_id: int) -> list[MonitorOrganizeOverride]:
    return list(
        db.scalars(
            select(MonitorOrganizeOverride)
            .where(MonitorOrganizeOverride.task_id == int(task_id))
            .order_by(MonitorOrganizeOverride.id.desc())
        ).all()
    )


def list_all_category_rules(db: Session) -> list[CategoryRule]:
    return list(
        db.scalars(
            select(CategoryRule).order_by(
                CategoryRule.media_type.asc(),
                CategoryRule.sort_order.asc(),
                CategoryRule.id.asc(),
            )
        ).all()
    )


def source_out(
    source: MonitorSource,
    db: Session,
    drive_type_map: dict[str, str] | None = None,
    local_watched_ids: set[int] | None = None,
) -> MonitorSourceOut:
    import logging
    from app.schemas.monitor_organize import MonitorSourceOut
    from app.services.monitor_organize.strategies import (
        FULL_RECONCILE_INTERVAL_SECONDS,
        load_source_strategy_state,
        resolve_monitor_strategy,
    )

    stype = str(getattr(source, "source_type", "account") or "account").strip().lower()
    dtype: str | None = "local" if stype == "local" else None
    if dtype is None and getattr(source, "account_name", ""):
        acc_name = str(source.account_name or "").strip()
        if drive_type_map is not None:
            dtype = drive_type_map.get(acc_name)
        else:
            dtype = get_drive_type_by_account_name(db, acc_name)
    resolved = resolve_monitor_strategy(
        source_type=stype,
        drive_type=dtype,
        requested_mode=getattr(source, "monitor_mode", "auto"),
        dir_path=source.dir_path,
    )
    base = MonitorSourceOut.model_validate(source).model_dump()
    base["monitor_mode"] = str(getattr(source, "monitor_mode", "auto") or "auto")
    base["drive_type"] = dtype
    base["effective_strategy"] = resolved.strategy
    base["effective_strategy_label"] = resolved.label
    base["effective_strategy_hint"] = resolved.hint

    # v2.50.0 (UX-06): 注入真实增量策略运行态遥测
    st = load_source_strategy_state(int(source.id))
    base["last_strategy_used"] = str(st.get("last_strategy_used") or "") or None
    base["last_strategy_detail"] = str(st.get("last_strategy_detail") or "") or None
    base["last_pruned_dirs"] = int(st.get("last_pruned_dirs") or 0)
    base["last_fast_skipped"] = bool(st.get("last_fast_skipped", False))
    last_full_ts = int(st.get("last_full_reconcile_ts") or 0)
    base["next_full_reconcile_at"] = (last_full_ts + FULL_RECONCILE_INTERVAL_SECONDS) if last_full_ts > 0 else None
    base["life_active_channel"] = str(st.get("life_active_channel") or "") or None
    if local_watched_ids is not None:
        base["local_watch_active"] = int(source.id) in local_watched_ids
    elif stype == "local":
        try:
            from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

            lw_st = local_monitor_watch_manager.status()
            base["local_watch_active"] = int(source.id) in {int(x) for x in (lw_st.get("watched_source_ids") or [])}
        except Exception as exc:
            logging.getLogger(__name__).debug("source_out read local_watcher status skipped source_id=%s err=%s", source.id, exc)
            base["local_watch_active"] = False
    else:
        base["local_watch_active"] = False
    return MonitorSourceOut.model_validate(base)
