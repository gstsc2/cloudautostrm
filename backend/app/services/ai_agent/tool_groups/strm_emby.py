"""AI Agent 工具组 2：STRM 同步、NFO 刮削、媒体库健康检查与 Emby/Plex/飞牛刷库（4 个工具）。"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.models.media_post import ExternalMediaTarget
from app.services.ai_agent.tool_groups.common import AgentToolSpec

logger = logging.getLogger(__name__)


def _tool_scrape_strm_nfo(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.strm_scrape import scraper

    action = str(args.get("action") or "status").strip().lower()
    if action == "status":
        progress = scraper.get_progress()
        listing = scraper.list_items(
            db,
            dir_prefix=str(args.get("dir_prefix") or "").strip() or None,
            only_missing_nfo=bool(args.get("only_missing_nfo", False)),
            page=1,
            page_size=20,
        )
        return {
            "ok": True,
            "progress": progress,
            "summary": listing.get("summary"),
            "total": listing.get("total"),
            "sample_items": [
                {
                    "id": int(it.id),
                    "title": it.title,
                    "media_type": it.media_type,
                    "status": it.status,
                    "rel_path": it.rel_path,
                    "strm_path": it.rel_path,
                    "has_nfo": bool(it.has_nfo),
                }
                for it in (listing.get("items") or [])[:15]
            ],
        }
    if action == "refresh_index":
        res = scraper.refresh_index(db)
        db.commit()
        return {"ok": True, "action": "refresh_index", "result": res}
    if action == "run":
        db.commit()
        raw_mode = str(args.get("mode") or "missing").strip().lower()
        scrape_mode = "overwrite" if raw_mode in ("all", "overwrite") else "missing_only"
        res = scraper.scrape_items(
            db,
            dir_prefix=str(args.get("dir_prefix") or "").strip() or None,
            mode=scrape_mode,
            download_images=bool(args.get("download_images", True)),
            download_episode_thumbs=bool(args.get("download_episode_thumbs", True)),
        )
        db.commit()
        return {"ok": True, "action": "run", "result": res}
    return {"ok": False, "error": f"不支持的 action: {action}（可选 status / refresh_index / run）"}

def _tool_check_strm_and_emby_health(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.services import core_client, dl302_strm, emby_drift, strm_health, three_way_reconcile

    # 每项只读巡检前提交释放事务，限制采样上限与 Emby 超时，避免 AI 对话拖慢 /dl302/config 与连接池
    db.commit()
    hc = strm_health.run_strm_health_check(db, auto_heal=False, limit=200)
    db.commit()
    try:
        reconcile = dl302_strm.reconcile_orphan_strm_files(db, dry_run=True, trigger="ai_agent")
    except Exception as exc:
        logger.warning("ai_agent check_strm_and_emby_health reconcile failed: %s", exc)
        reconcile = {"error": str(exc)[:200]}
    db.commit()
    try:
        three_way = three_way_reconcile.build_three_way_reconcile(db, sample_limit=20)
    except Exception as exc:
        logger.warning("ai_agent check_strm_and_emby_health three_way failed: %s", exc)
        three_way = {"summary": {"error": str(exc)[:200]}}
    db.commit()
    try:
        drift = emby_drift.build_emby_drift_report(db, sample_limit=20)
    except Exception as exc:
        logger.warning("ai_agent check_strm_and_emby_health emby_drift failed: %s", exc)
        drift = {"message": f"Emby 漂移检查失败：{str(exc)[:180]}"}
    dl2_stats = core_client.fetch_core_stats(timeout=1.5)
    cas_stats = core_client.get_cas_engine_stats()
    return {
        "ok": True,
        "strm_health": {
            "checked": hc.get("checked"),
            "healthy": hc.get("healthy"),
            "broken": hc.get("broken"),
            "message": hc.get("message"),
        },
        "strm_reconcile": {
            "expected_count": reconcile.get("expected_count"),
            "disk_count": reconcile.get("disk_count"),
            "orphan_count": reconcile.get("orphan_count"),
        },
        "three_way_summary": three_way.get("summary"),
        "emby_drift": {
            "local_strm_count": drift.get("local_strm_count"),
            "strm_only_total": drift.get("strm_only_total"),
            "emby_only_total": drift.get("emby_only_total"),
            "targets": drift.get("targets"),
            "message": drift.get("message"),
        },
        "dl2_stats": {
            "enabled": dl2_stats.get("enabled"),
            "supported_drives": dl2_stats.get("supported_drives"),
            "hits": dl2_stats.get("hits"),
            "misses": dl2_stats.get("misses"),
            "p95_ms": dl2_stats.get("p95_ms"),
            "proxy_cache": dl2_stats.get("proxy_cache"),
        },
        "cas_engine": {
            "backend": cas_stats.get("backend"),
            "hash_cache_entries": cas_stats.get("hash_cache_entries"),
            "local_cas_files": cas_stats.get("local_cas_files"),
        },
    }

def _tool_sync_strm_files(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import dl302_strm

    mode = str(args.get("mode") or "full").strip().lower()
    if mode not in ("full", "incremental"):
        mode = "full"
    db.commit()
    res = dl302_strm.run_strm_sync(
        db,
        mode=mode,
        prune_orphans=bool(args.get("prune_orphans", False)),
        refresh_first=bool(args.get("refresh_first", False)),
        trigger="ai_agent",
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}

def _tool_refresh_emby_media_targets(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.media_post import refresh as media_refresh

    target_name = str(args.get("target_name") or "").strip()
    stmt = select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))
    if target_name:
        stmt = stmt.where(ExternalMediaTarget.name == target_name)
    targets = db.execute(stmt).scalars().all()
    if not targets:
        return {"ok": False, "error": "没有匹配的已启用外部媒体库目标"}
    results = []
    for t in targets:
        outcome = media_refresh.refresh_target(db, t, trigger="ai_agent")
        results.append({"target_id": int(t.id), "name": t.name, "kind": t.kind, **outcome})
    db.commit()
    return {"ok": True, "results": results}


def build_tool_specs() -> list[AgentToolSpec]:
    return [
                AgentToolSpec(
                    name="scrape_strm_nfo",
                    category="organize",
                    category_label="整理与刮削",
                    label="媒体库 NFO 与海报元数据刮削",
                    description="查看 NFO 刮削统计与进度（action=status）、刷新 STRM 刮削索引（action=refresh_index），或触发 NFO/海报刮削（action=run）。",
                    default_risk="medium",
                    required_permission=TASK_RUN,
                    parameters={
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["status", "refresh_index", "run"], "default": "status"},
                            "dir_prefix": {"type": "string", "description": "可选目录前缀过滤，如 电视剧/韩剧"},
                            "mode": {"type": "string", "enum": ["missing", "all"], "default": "missing", "description": "missing=仅补缺，all=全量重刮"},
                            "only_missing_nfo": {"type": "boolean", "default": False},
                            "download_images": {"type": "boolean", "default": True},
                            "download_episode_thumbs": {"type": "boolean", "default": True},
                        },
                        "required": ["action"],
                    },
                    handler=_tool_scrape_strm_nfo,
                    risk_resolver=lambda a: "read" if str(a.get("action") or "status").lower() == "status" else "medium",
                    summary_builder=lambda a: (
                        f"执行媒体库刮削（{a.get('action')}）",
                        f"将对 {a.get('dir_prefix') or '全媒体库'} 执行 NFO/海报刮削（mode={a.get('mode') or 'missing'}）。",
                    ),
                ),
                AgentToolSpec(
                    name="check_strm_and_emby_health",
                    category="strm_playback",
                    category_label="STRM 与 302 播放",
                    label="STRM 巡检、三方对账与 Emby 漂移检查",
                    description="一站式只读巡检：检查所有 .strm 健康度、孤儿对账、网盘缓存/STRM/Emby 三方对账、Emby 漂移及 /dl2 旁路统计。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={"type": "object", "properties": {}},
                    handler=_tool_check_strm_and_emby_health,
                ),
                AgentToolSpec(
                    name="sync_strm_files",
                    category="strm_playback",
                    category_label="STRM 与 302 播放",
                    label="同步生成 STRM 文件",
                    description="全量或增量重建 .strm 文件，可选先刷新网盘缓存及清理孤儿 .strm。",
                    default_risk="medium",
                    required_permission=TASK_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "mode": {"type": "string", "enum": ["full", "incremental"], "default": "full"},
                            "prune_orphans": {"type": "boolean", "default": False, "description": "是否清理磁盘孤儿 .strm"},
                            "refresh_first": {"type": "boolean", "default": False, "description": "同步前是否先刷新缓存"},
                        },
                    },
                    handler=_tool_sync_strm_files,
                    summary_builder=lambda a: (
                        f"同步生成 STRM（{a.get('mode') or 'full'}）",
                        f"将触发 STRM 同步，prune_orphans={bool(a.get('prune_orphans', False))}，refresh_first={bool(a.get('refresh_first', False))}。",
                    ),
                ),
                AgentToolSpec(
                    name="refresh_emby_media_targets",
                    category="strm_playback",
                    category_label="STRM 与 302 播放",
                    label="刷新 Emby / 外部媒体库",
                    description="触发已启用的外部媒体库目标（如 Emby 小猫影视）执行入库刷新。",
                    default_risk="medium",
                    required_permission=TASK_RUN,
                    parameters={
                        "type": "object",
                        "properties": {
                            "target_name": {"type": "string", "description": "可选目标名，不传则刷新全部已启用目标"},
                        },
                    },
                    handler=_tool_refresh_emby_media_targets,
                    summary_builder=lambda a: (
                        f"刷新外部媒体库：{a.get('target_name') or '全部已启用目标'}",
                        "将向外部媒体服务器发送入库刷新请求。",
                    ),
                ),
    ]
