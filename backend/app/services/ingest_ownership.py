"""v2.66.0: `IngestOwnership` 所有权契约与双向闭环（追剧 × 监控整理）。

核心语义：
1. **所有权裁定（`resolve_ingest_ownership`）**：
   - 当追剧保存路径落入任意已启用（`enabled=True`）同账号云盘 `MonitorSource` 目录时，
     裁定 `owner="monitor_organize"`：追剧仅负责采集/转存，将重命名、刷库与入库通知权移交给监控整理，
     彻底消灭「追剧改名 + 监控再改名 + 追剧通知 + 联动通知 + 整理通知」多重撞车与刷屏；
   - 否则裁定 `owner="drama_direct"`：追剧直存媒体库，由追剧发射 `StorageMutationEvent` 并统一发通知。
2. **反向回调（`on_work_ingested`）**：
   - 监控整理 / 洗版完成后反向回调 `on_work_ingested(db, tmdb_id=..., season=..., episodes=..., quality=...)`，
     自动刷新匹配追剧任务的 `drama_episode_progress_index`、`extra_json["quality_state"]` 与已入库进度视图。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import posixpath
import re
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services.drama_progress_index import (
    MAIN_CONTENT_VARIANT,
    normalize_content_variant,
    upsert_drama_episode_progress,
)

logger = logging.getLogger(__name__)


def _norm_cloud_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == "/":
        return "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/") or "/"


def _path_is_within(child: str, parent: str) -> bool:
    c = _norm_cloud_path(child)
    p = _norm_cloud_path(parent)
    if p == "/":
        return True
    return c == p or c.startswith(p + "/")


def _utc_iso_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class IngestOwnershipDecision:
    owner: str  # "monitor_organize" | "drama_direct"
    monitor_source_id: int | None = None
    monitor_source_path: str = ""
    handoff_rename: bool = False
    handoff_media_refresh: bool = False
    handoff_notify: bool = False

    @property
    def is_monitor_owned(self) -> bool:
        return self.owner == "monitor_organize"


def resolve_ingest_ownership(
    db: Session,
    *,
    account_name: str | None,
    savepath: str | None,
) -> IngestOwnershipDecision:
    """裁定追剧保存目录的所有权：若落入活跃监控源目录则将整理/重命名/刷库/通知权移交监控整理。"""
    norm_save = _norm_cloud_path(savepath)
    clean_acct = str(account_name or "").strip()
    if not norm_save or norm_save == "/":
        return IngestOwnershipDecision(owner="drama_direct")

    try:
        rows = (
            db.execute(
                select(MonitorSource).where(
                    MonitorSource.enabled.is_(True),
                    MonitorSource.source_type != "local",
                )
            )
            .scalars()
            .all()
        )
    except Exception as exc:
        logger.debug("resolve_ingest_ownership query MonitorSource fallback: %s", exc)
        return IngestOwnershipDecision(owner="drama_direct")

    best_match: tuple[int, int, str] | None = None
    for src in rows:
        src_acct = str(getattr(src, "account_name", "") or "").strip()
        if clean_acct and src_acct and src_acct != clean_acct:
            continue
        src_path = _norm_cloud_path(getattr(src, "dir_path", ""))
        if not src_path or src_path == "/":
            continue
        if _path_is_within(norm_save, src_path):
            # 优先匹配最长（最具体）的源目录前缀
            cand = (len(src_path), int(src.id), src_path)
            if best_match is None or cand[0] > best_match[0]:
                best_match = cand

    if best_match is not None:
        return IngestOwnershipDecision(
            owner="monitor_organize",
            monitor_source_id=best_match[1],
            monitor_source_path=best_match[2],
            handoff_rename=True,
            handoff_media_refresh=True,
            handoff_notify=True,
        )
    return IngestOwnershipDecision(owner="drama_direct")


def _parse_quality_rank_and_label(quality: str | int | None) -> tuple[int, str]:
    from app.services.drama_quality_policy import QUALITY_LABEL_TO_RANK, detect_resolution_rank

    if isinstance(quality, int) and not isinstance(quality, bool):
        rank = max(0, min(4, int(quality)))
        rev = {v: k for k, v in QUALITY_LABEL_TO_RANK.items()}
        return rank, rev.get(rank, "unknown")
    text = str(quality or "").strip().lower()
    if not text:
        return 1, "unknown"
    if text in QUALITY_LABEL_TO_RANK:
        return QUALITY_LABEL_TO_RANK[text], text
    rank, label = detect_resolution_rank(text)
    return int(rank), str(label or "unknown")


def on_work_ingested(
    db: Session,
    *,
    tmdb_id: int | None,
    season: int | None = 1,
    episodes: Sequence[int] | None = None,
    quality: str | int | None = None,
    content_variant: str = MAIN_CONTENT_VARIANT,
    account_id: int | None = None,
    file_size: int | None = None,
    fid: str | None = None,
    task_id: int | None = None,
    is_upgrade: bool = False,
    from_quality: str = "",
    files: Sequence[dict[str, Any]] | None = None,
    order_mode: str = "aired",
    group_id: str | None = None,
) -> dict[str, Any]:
    """监控整理 / 洗版完成后的反向回调：同步刷新匹配追剧任务的进度索引与 `quality_state`。"""
    from app.services.drama_quality_policy import normalize_quality_state, record_upgraded_episode

    ep_list = sorted({int(e) for e in (episodes or ()) if isinstance(e, (int, float)) and not isinstance(e, bool) and int(e) > 0})
    eff_season = int(season if season is not None else 1)
    q_rank, q_label = _parse_quality_rank_and_label(quality)
    eff_cv = normalize_content_variant(content_variant)

    if task_id is not None and int(task_id) > 0:
        tasks = [t for t in [db.get(Task, int(task_id))] if t is not None]
    elif tmdb_id is not None and int(tmdb_id) > 0:
        tasks = (
            db.execute(
                select(Task).where(
                    Task.task_type == "drama",
                    Task.tmdb_id == int(tmdb_id),
                    Task.episode_order_mode == order_mode,
                    Task.tmdb_episode_group_id == group_id,
                    (Task.tmdb_media_type.is_(None) | (Task.tmdb_media_type == "tv")),
                )
            )
            .scalars()
            .all()
        )
    else:
        return {"ok": True, "matched_tasks": 0, "updated_episodes": 0, "quality_rank": q_rank}

    if not tasks:
        return {"ok": True, "matched_tasks": 0, "updated_episodes": 0, "quality_rank": q_rank}

    now_utc = datetime.now(timezone.utc)
    updated_eps_total = 0
    from app.services.drama_writer_scope import guard_callbacks
    tasks.sort(key=lambda task: task.id)
    guard_callbacks(db, [task.id for task in tasks])
    matched_ids: list[int] = []
    for task in tasks:
        tid = int(task.id)
        matched_ids.append(tid)
        if ep_list:
            entries = list(files) if files is not None else [
                {
                    "season": eff_season,
                    "episode": ep,
                    "content_variant": eff_cv,
                    "quality_rank": q_rank,
                    "file_size": file_size,
                    "fid": fid if len(ep_list) == 1 else None,
                    "source_kind": "organize",
                }
                for ep in ep_list
            ]
            updated_eps_total += upsert_drama_episode_progress(
                db,
                task_id=tid,
                account_id=account_id,
                entries=entries,
            )
        # 同步刷新 Task.extra_json["quality_state"]（仅针对正片 main 避免衍生版污染正片 quality_state；走原子合并保 gap_fill_v1）
        if eff_cv == MAIN_CONTENT_VARIANT and ep_list:
            from app.services.drama_gap_fill_policy import _atomic_update_task_extra

            def _mutate_qstate(extra: dict[str, Any]) -> tuple[bool, None]:
                qstate = normalize_quality_state(extra.get("quality_state"))
                pending = qstate.setdefault("pending_episodes", {})
                for ep in ep_list:
                    ep_key = f"S{eff_season:02d}E{ep:02d}"
                    pending.pop(ep_key, None)
                    if is_upgrade:
                        record_upgraded_episode(
                            qstate,
                            ep_key,
                            from_quality=from_quality,
                            to_quality=q_label,
                            now_utc=now_utc,
                        )
                qstate["last_ingested_at"] = _utc_iso_z()
                extra["quality_state"] = qstate
                return True, None

            _atomic_update_task_extra(db, tid, _mutate_qstate, commit=False)
    db.flush()
    return {
        "ok": True,
        "matched_tasks": len(matched_ids),
        "task_ids": matched_ids,
        "updated_episodes": updated_eps_total,
        "quality_rank": q_rank,
        "quality_label": q_label,
        "content_variant": eff_cv,
    }


def notify_drama_tasks_after_organize_run(db: Session, run_id: int) -> dict[str, Any]:
    """在监控整理执行完成后，从本次成功入库的计划项提取 `(tmdb_id, season, episodes, quality)` 反向回调追剧进度。"""
    from app.models.drive_account import DriveAccount
    from app.models.monitor_file_record import MonitorFileRecord
    from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
    from app.services.drama_progress_index import extract_content_variant_from_name, extract_progress_entry_from_file
    from app.services.drama_quality_policy import parse_media_quality

    items = (
        db.execute(
            select(MonitorOrganizePlanItem, MonitorFileRecord.size, MonitorFileRecord.identified_json)
            .outerjoin(MonitorFileRecord, MonitorFileRecord.id == MonitorOrganizePlanItem.file_record_id).where(
                MonitorOrganizePlanItem.run_id == int(run_id),
                MonitorOrganizePlanItem.status.in_(["applied", "success"]),
            )
        )
        .all()
    )
    if not items:
        return {"ok": True, "callbacks": 0, "matched_tasks": 0}

    account = db.scalar(select(DriveAccount.id).join(MonitorSource, MonitorSource.account_name == DriveAccount.name)
                        .join(MonitorOrganizeRun, MonitorOrganizeRun.source_id == MonitorSource.id)
                        .where(MonitorOrganizeRun.id == run_id, MonitorSource.source_type == "account"))
    grouped: dict[tuple, list[dict]] = {}
    for it, size, identified in items:
        tid = getattr(it, "tmdb_id", None)
        ep = getattr(it, "episode", None)
        if not tid or not ep or int(ep) <= 0 or it.media_type == "movie":
            continue
        sn = int(it.season if it.season is not None else 1)
        dst_name = str(getattr(it, "target_name", "") or getattr(it, "origin_name", "") or "").strip()
        dst_dir = str(getattr(it, "target_dir", "") or posixpath.dirname(str(getattr(it, "origin_path", "") or "")) or "")
        dst_full = f"{dst_dir.rstrip('/')}/{dst_name}" if dst_dir and dst_name else dst_name
        cv = extract_content_variant_from_name(dst_name, full_path=dst_full)
        qinfo = parse_media_quality(dst_name, parent_path=dst_dir)
        # The runner appends these outcomes only after successfully moving the old file.
        result = str(it.reason or "").rsplit("；", 1)[-1]
        upgraded = result.startswith(("智能洗版升级成功（", "智能洗版原地升级成功（", "跨格式智能洗版升级成功（"))
        old = re.search(r"vs 旧\[([^]]+)\]", result) if upgraded else None
        from_quality = _parse_quality_rank_and_label(old[1])[1] if old else ""
        try:
            meta = json.loads(identified or "{}")
        except (TypeError, ValueError) as exc:
            logger.warning("Invalid organize order metadata item=%s (%s)", it.id, type(exc).__name__)
            continue
        if not isinstance(meta, dict):
            continue
        gid = meta.get("episode_group_id") or None
        mode = meta.get("episode_order_mode") or ("episode_group" if gid else "aired")
        gkey = (int(tid), sn, cv, upgraded, from_quality, int(qinfo.rank), mode, gid)
        file = extract_progress_entry_from_file(filename=dst_name, full_path=dst_full) or {}
        if file.get("episode") != ep:
            file.pop("episode_end", None)
        file.update(season=sn, episode=int(ep), fid=it.fid, file_size=size, full_path=dst_full,
                    quality_rank=int(qinfo.rank), content_variant=cv, source_kind="organize")
        grouped.setdefault(gkey, []).append(file)

    callbacks = 0
    matched_tasks = 0
    for (tid, sn, cv, upgraded, from_quality, rank, mode, gid), files in grouped.items():
        res = on_work_ingested(
            db,
            tmdb_id=tid,
            season=sn,
            episodes=[f["episode"] for f in files],
            quality=rank,
            is_upgrade=upgraded,
            from_quality=from_quality,
            content_variant=cv,
            account_id=account, files=files, order_mode=mode, group_id=gid,
        )
        callbacks += 1
        matched_tasks += int(res.get("matched_tasks") or 0)
    return {"ok": True, "callbacks": callbacks, "matched_tasks": matched_tasks}


__all__ = [
    "IngestOwnershipDecision",
    "notify_drama_tasks_after_organize_run",
    "on_work_ingested",
    "resolve_ingest_ownership",
]
