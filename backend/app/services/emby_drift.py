"""v2.26.0 / C 方案：Emby 反向对账（第 4 方）。

现有 `three_way_reconcile` 覆盖「DB ↔ 网盘 ↔ `.strm`」三方；本模块补上**第 4 方 Emby 条目**，
用来发现两类漂移：

- `strm_only`：本地有 `.strm` 但 Emby 没有条目 —— 最常见（刚生成还没刷库），也可能是
  「用户在 Emby 里删了条目」留下的孤儿；
- `emby_only`：Emby 有条目但本地 `.strm` 已不在 —— 死条目，点开会 404。

**只报告，不自动删**：`emby_only` 到底该删条目还是该补文件，判断权交给人（自动删风险太大）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import validate_outbound_url
from app.models.media_post import ExternalMediaTarget
from app.services.dl302_strm import load_effective_strm_config

logger = logging.getLogger(__name__)

_ITEM_TYPES = "Movie,Episode"
_PAGE = 500


def text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def suffix_index(local: set[str]) -> dict[str, str]:
    """建立「任意后缀 → 完整相对路径」索引。

    原因：Emby 媒体库的 Locations 可能指向 strm 根的子目录（例如
    `/media/strm/cloudautostrm/电影/外语电影`），此时从条目 Path 减去 location
    得到的相对路径比本地 rel 少几级；用后缀匹配才能正确对齐。
    """
    index: dict[str, str] = {}
    for rel in local:
        parts = rel.split("/")
        for i in range(len(parts)):
            suffix = "/".join(parts[i:])
            index.setdefault(suffix, rel)
    return index


def local_strm_paths(root: Path) -> set[str]:
    out: set[str] = set()
    if not root.exists():
        return out
    try:
        for p in root.rglob("*.strm"):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                if rel:
                    out.add(rel)
    except OSError as exc:  # pragma: no cover
        logger.warning("扫描本地 STRM 失败 root=%s err=%s", root, exc)
    return out


def emby_libraries(url: str, token: str, timeout: int) -> list[dict[str, Any]]:
    resp = requests.get(
        f"{url}/emby/Library/VirtualFolders",
        headers={"X-Emby-Token": token},
        timeout=timeout,
        allow_redirects=False,
    )
    resp.raise_for_status()
    raw = resp.json()
    rows = raw if isinstance(raw, list) else (raw.get("Items") if isinstance(raw, dict) else [])
    libs = []
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        lid = text(item.get("ItemId") or item.get("Id"))
        if not lid:
            continue
        libs.append(
            {
                "id": lid,
                "name": text(item.get("Name")),
                "locations": [text(p) for p in (item.get("Locations") or []) if text(p)],
            }
        )
    return libs


# 兼容旧私有符号别名
_text = text
_suffix_index = suffix_index
_local_strm_paths = local_strm_paths
_emby_libraries = emby_libraries


def _emby_items(url: str, token: str, library_id: str, timeout: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    start = 0
    while True:
        resp = requests.get(
            f"{url}/emby/Items",
            params={
                "ParentId": library_id,
                "Recursive": "true",
                "IncludeItemTypes": _ITEM_TYPES,
                "Fields": "Path",
                "EnableImages": "false",
                "Limit": _PAGE,
                "StartIndex": start,
            },
            headers={"X-Emby-Token": token},
            timeout=timeout,
            allow_redirects=False,
        )
        resp.raise_for_status()
        raw = resp.json()
        rows = raw.get("Items") if isinstance(raw, dict) else []
        rows = rows or []
        items.extend([r for r in rows if isinstance(r, dict)])
        total = int((raw or {}).get("TotalRecordCount") or 0) if isinstance(raw, dict) else 0
        start += len(rows)
        if not rows or start >= total or len(items) >= 20000:
            break
    return items


def build_emby_drift_report(db: Session, *, sample_limit: int = 20, timeout: int = 15) -> dict[str, Any]:
    """对账 Emby 条目 vs 本地 `.strm`，只报告不修改。"""
    cfg = load_effective_strm_config(db)
    root = Path(str(cfg.get("strm_root_dir") or "/strm"))
    local = _local_strm_paths(root)
    local_index = _suffix_index(local)
    # 只对账「本项目 strm 目录下」的条目：容器内根是 `/strm`，Emby 侧看到的是
    # `/media/strm/cloudautostrm/...`；其它业务线的库（如 `/media/115/...`）一律跳过。
    markers = ("/strm/", "/" + root.name + "/")

    targets = db.execute(
        select(ExternalMediaTarget).where(
            ExternalMediaTarget.enabled.is_(True),
            ExternalMediaTarget.kind == "emby",
        )
    ).scalars().all()

    report: dict[str, Any] = {
        "ok": True,
        "strm_root": str(root),
        "local_strm_count": len(local),
        "targets": [],
        "strm_only_total": 0,
        "emby_only_total": 0,
        "strm_only_samples": [],
        "emby_only_samples": [],
        "message": "",
    }
    if not targets:
        report["message"] = "没有启用中的 Emby 媒体库目标，跳过对账"
        return report

    strm_only_all: list[str] = []
    emby_only_all: list[str] = []

    for target in targets:
        url = _text(getattr(target, "url", "")).rstrip("/")
        token = _text(getattr(target, "token", ""))
        entry: dict[str, Any] = {"target_id": getattr(target, "id", None), "name": _text(getattr(target, "name", "")), "ok": True}
        if not url or not token:
            entry.update({"ok": False, "message": "缺少 url 或 token"})
            report["targets"].append(entry)
            continue
        try:
            validate_outbound_url(url)
            libs = _emby_libraries(url, token, timeout)
        except Exception as exc:
            entry.update({"ok": False, "message": f"读取媒体库失败：{exc}"[:200]})
            report["targets"].append(entry)
            continue

        emby_rel: set[str] = set()
        lib_stats: list[dict[str, Any]] = []
        ignored_total = 0
        for lib in libs:
            locs = [loc.rstrip("/") for loc in lib["locations"] if loc]
            if not locs:
                continue
            try:
                items = _emby_items(url, token, lib["id"], timeout)
            except Exception as exc:
                lib_stats.append({"id": lib["id"], "name": lib["name"], "ok": False, "message": f"{exc}"[:160]})
                continue
            counted = 0
            ignored = 0
            for item in items:
                path = _text(item.get("Path"))
                if not path or not path.endswith(".strm"):
                    continue
                if not any(m in path for m in markers):
                    ignored += 1  # 属于其它业务线/其它媒体库，不参与本项目对账
                    continue
                for loc in locs:
                    if path.startswith(loc + "/"):
                        rel = path[len(loc) + 1 :]
                        # Emby 的 location 可能比 strm 根更靠里：用后缀索引补齐层级
                        emby_rel.add(local_index.get(rel, rel))
                        counted += 1
                        break
            ignored_total += ignored
            lib_stats.append(
                {"id": lib["id"], "name": lib["name"], "ok": True, "strm_items": counted, "ignored_items": ignored}
            )

        lib_failures = [ls for ls in lib_stats if not ls.get("ok")]
        if lib_failures:
            entry["ok"] = False
            entry["message"] = f"{len(lib_failures)} 个媒体库读取失败"

        strm_only = sorted(local - emby_rel)
        emby_only = sorted(emby_rel - local)
        entry.update(
            {
                "libraries": lib_stats,
                "emby_strm_count": len(emby_rel),
                "ignored_items": ignored_total,
                "strm_only": len(strm_only),
                "emby_only": len(emby_only),
            }
        )
        report["targets"].append(entry)
        strm_only_all.extend(strm_only)
        emby_only_all.extend(emby_only)

    failed_targets = [t for t in report["targets"] if not t.get("ok")]
    report["ok"] = len(failed_targets) == 0
    report["strm_only_total"] = len(set(strm_only_all))
    report["emby_only_total"] = len(set(emby_only_all))
    report["strm_only_samples"] = sorted(set(strm_only_all))[:sample_limit]
    report["emby_only_samples"] = sorted(set(emby_only_all))[:sample_limit]
    if failed_targets:
        err_names = "、".join(str(t.get("name") or f"#{t.get('target_id')}") for t in failed_targets[:3])
        report["message"] = (
            f"Emby 对账异常（{len(failed_targets)}/{len(report['targets'])} 个目标失败：{err_names}）；"
            f"本地 {len(local)} 个 .strm，已比对目标缺失 {report['strm_only_total']} 个、死条目 {report['emby_only_total']} 个"
        )
    else:
        report["message"] = (
            f"Emby 对账完成：本地 {len(local)} 个 .strm，"
            f"Emby 缺失 {report['strm_only_total']} 个、死条目 {report['emby_only_total']} 个"
        )
    return report


def reconcile_emby_drift(db: Session, *, action: str = "refresh_emby", trigger: str = "manual") -> dict[str, Any]:
    """v2.40.0: Emby 漂移一键安全对齐（refresh_emby 刷库补齐/清死条 | prune_stale_cache 清理过期台账与刮削索引）。"""
    from sqlalchemy import delete as sa_delete
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.models.monitor_file_record import MonitorFileRecord
    from app.models.monitor_source import MonitorSource
    from app.services.media_post.refresh import refresh_all_enabled
    from app.services.media_sync_hooks import prune_dead_strm_scrape_items, resolve_strm_root_dir

    act = str(action or "").strip().lower()
    if act == "refresh_emby":
        ref = refresh_all_enabled(db, paths=None, trigger=f"emby_drift:{trigger}")
        db.commit()
        return {
            "ok": bool(ref.get("ok")),
            "action": act,
            "refreshed_targets": int(ref.get("success") or 0),
            "failed_targets": int(ref.get("failed") or 0),
            "message": f"已触发 {ref.get('success', 0)} 个媒体库目标刷库（失败 {ref.get('failed', 0)}）",
        }

    if act == "prune_stale_cache":
        strm_root = resolve_strm_root_dir(db)
        pruned_scrape = prune_dead_strm_scrape_items(db, strm_root=strm_root)

        # 清理在有 lsdir_cache 账号上已彻底消失的历史 MonitorFileRecord（绝不触碰网盘）
        acc_map = {str(a.name or "").strip(): int(a.id) for a in db.execute(select(DriveAccount)).scalars().all()}
        cache_aids = set(int(x) for x in db.execute(select(DriveAccountLsdirCache.account_id).distinct()).scalars().all())
        cached_paths: dict[int, set[str]] = {aid: set() for aid in cache_aids}
        all_cached_paths: set[str] = set()
        if cache_aids:
            for r_aid, r_fp in db.execute(
                select(DriveAccountLsdirCache.account_id, DriveAccountLsdirCache.full_path).where(
                    DriveAccountLsdirCache.is_dir.is_(False)
                )
            ).all():
                norm = ("/" + str(r_fp or "").replace("\\", "/").strip("/")).lower()
                cached_paths.setdefault(int(r_aid), set()).add(norm)
                all_cached_paths.add(norm)

        stale_mfr_ids: list[int] = []
        mrows = db.execute(
            select(
                MonitorFileRecord.id,
                MonitorFileRecord.dest_path,
                MonitorFileRecord.plan_json,
                MonitorSource.source_type,
                MonitorSource.account_name,
            )
            .outerjoin(MonitorSource, MonitorFileRecord.source_id == MonitorSource.id)
            .where(MonitorFileRecord.status.in_(("applied", "organized", "done")))
        ).all()
        for mid, dp, pjson, stype, aname in mrows:
            tp = str(dp or "").strip()
            if not tp:
                continue
            if str(stype or "account").lower() in ("local", "offline"):
                if not Path(tp).is_file():
                    stale_mfr_ids.append(int(mid))
            else:
                # 优先取 plan_json 中记录的实际目标账号，避免跨账号整理时误按源账号缓存删掉有效台账
                target_acc_name = ""
                if pjson:
                    try:
                        pj = json.loads(pjson)
                        if isinstance(pj, dict):
                            target_acc_name = str(pj.get("target_account_name") or pj.get("target_account") or "").strip()
                    except (ValueError, TypeError):
                        target_acc_name = ""
                eff_acc_name = target_acc_name or str(aname or "").strip()
                aid = acc_map.get(eff_acc_name) if eff_acc_name else None
                if aid is not None and aid in cache_aids:
                    norm = ("/" + tp.replace("\\", "/").strip("/")).lower()
                    # 若在目标/源账号缓存中不存在，但仍在其他任意已缓存账号中存在（跨账号落盘），保护不误删
                    if norm not in cached_paths.get(aid, set()) and norm not in all_cached_paths:
                        stale_mfr_ids.append(int(mid))

        pruned_mfr = 0
        if stale_mfr_ids:
            res = db.execute(sa_delete(MonitorFileRecord).where(MonitorFileRecord.id.in_(stale_mfr_ids)))
            pruned_mfr = int(res.rowcount or len(stale_mfr_ids))
        db.commit()
        return {
            "ok": True,
            "action": act,
            "pruned_scrape_items": pruned_scrape,
            "pruned_monitor_records": pruned_mfr,
            "message": f"已清理失效刮削索引 {pruned_scrape} 条、已删文件的过期入库台账 {pruned_mfr} 条（未动网盘文件）",
        }

    return {"ok": False, "action": act, "message": f"不支持的对齐动作：{act}"}


__all__ = ["build_emby_drift_report", "reconcile_emby_drift"]
