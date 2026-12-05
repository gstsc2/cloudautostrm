"""F-039 STRM 死链巡检与一键自愈：校验 .strm 目标路径是否在 lsdir 缓存或本地 dl302 可达，支持自动重建。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import operation_logs
from app.services.dl302_settings import load_dl302_config
from app.services.dl302_strm import rebuild_dl302_strm

logger = logging.getLogger(__name__)


def _extract_media_rel_from_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    path = unquote(urlsplit(text).path or "")
    return path.strip()


def run_strm_health_check(
    db: Session,
    *,
    strm_root: str | Path | None = None,
    probe_http: bool = False,
    auto_heal: bool = False,
    limit: int = 500,
) -> dict[str, Any]:
    """扫描 .strm 文件并检查死链（空文件 / 无效 URL / 缓存中无对应网盘条目 / 可选 HEAD 探测）。"""
    setting = db.scalars(select(DL302Setting).order_by(DL302Setting.id.asc())).first()
    cfg = load_dl302_config(setting) if setting is not None else {}
    root = Path(strm_root) if strm_root else Path(str(cfg.get("strm_root_dir") or "/strm"))

    if not root.exists() or not root.is_dir():
        res = {
            "ok": True,
            "strm_root": str(root),
            "checked": 0,
            "healthy": 0,
            "broken": 0,
            "broken_items": [],
            "healed": False,
            "message": f"STRM 目录不存在或为空：{root}",
        }
        operation_logs.write_operation_log(
            db, module="strm_health", action="health_check", status="skipped", summary=res["message"], detail=res
        )
        return res

    # P2-2 (M-25): 5,000 行主键游标 + 列投影提取缓存文件名，防 PB 级全表 .all() OOM
    cached_names: set[str] = set()
    use_cache_check = False
    last_id = 0
    batch_size = 5000
    while True:
        batch = db.execute(
            select(
                DriveAccountLsdirCache.id,
                DriveAccountLsdirCache.name,
                DriveAccountLsdirCache.full_path,
            )
            .where(
                DriveAccountLsdirCache.is_dir.is_(False),
                DriveAccountLsdirCache.id > last_id,
            )
            .order_by(DriveAccountLsdirCache.id.asc())
            .limit(batch_size)
        ).all()
        if not batch:
            break
        use_cache_check = True
        for _rid, raw_name, raw_fp in batch:
            n_val = str(raw_name or "").strip().lower()
            if n_val:
                cached_names.add(n_val)
            else:
                fp_val = str(raw_fp or "").strip().lower()
                if fp_val:
                    cached_names.add(fp_val.rsplit("/", 1)[-1] if "/" in fp_val else fp_val)
        last_id = int(batch[-1][0])
        if len(batch) < batch_size:
            break

    strm_files = sorted(root.rglob("*.strm"))[: max(1, min(5000, int(limit)))]
    checked = 0
    healthy = 0
    broken_items: list[dict[str, Any]] = []

    for sf in strm_files:
        checked += 1
        rel = str(sf.relative_to(root)).replace("\\", "/")
        try:
            content = sf.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
            target_url = content[0].strip() if content else ""
        except OSError as exc:
            broken_items.append({"rel_path": rel, "strm_path": rel, "reason": f"读取失败：{exc}"})
            continue

        if not target_url:
            broken_items.append({"rel_path": rel, "strm_path": rel, "reason": "空 .strm 文件"})
            continue

        parsed = urlsplit(target_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            broken_items.append({"rel_path": rel, "strm_path": rel, "url": target_url[:200], "reason": "非法目标 URL"})
            continue

        url_path = _extract_media_rel_from_url(target_url)
        fname = url_path.rsplit("/", 1)[-1].lower() if url_path else ""
        if use_cache_check and fname and fname not in cached_names:
            broken_items.append(
                {
                    "rel_path": rel,
                    "strm_path": rel,
                    "url": target_url[:200],
                    "reason": "lsdir 缓存中未找到对应网盘文件（可能已删除或缓存过期）",
                }
            )
            continue

        if probe_http:
            try:
                from app.core.net_safety import validate_outbound_url

                host_l = (parsed.hostname or "").lower()
                # 允许探测本机 dl302 端口，其他目标走标准出站 URL 校验拦截云元数据/SSRF
                if host_l not in ("127.0.0.1", "localhost"):
                    validate_outbound_url(target_url)
                resp = requests.head(target_url, timeout=5, allow_redirects=False)
                if resp.status_code >= 400:
                    broken_items.append(
                        {
                            "rel_path": rel,
                            "strm_path": rel,
                            "url": target_url[:200],
                            "reason": f"HTTP 探测失败（状态码 {resp.status_code}）",
                        }
                    )
                    continue
            except Exception as exc:
                broken_items.append({"rel_path": rel, "strm_path": rel, "url": target_url[:200], "reason": f"HTTP 探测异常：{exc}"})
                continue

        healthy += 1

    healed = False
    heal_result: dict[str, Any] | None = None
    if auto_heal and broken_items:
        try:
            heal_result = rebuild_dl302_strm(db, trigger="strm_health.auto_heal")
            healed = bool(heal_result.get("ok"))
        except Exception as exc:
            heal_result = {"ok": False, "message": str(exc)}

    status = "success" if not broken_items else ("partial" if healed else "failed")
    msg = (
        f"STRM 巡检完成：共检查 {checked} 个，正常 {healthy} 个，异常 {len(broken_items)} 个"
        + ("（已触发自动重建自愈）" if healed else "")
    )
    out = {
        "ok": True,
        "strm_root": str(root),
        "checked": checked,
        "healthy": healthy,
        "broken": len(broken_items),
        "broken_items": broken_items[:100],
        "healed": healed,
        "heal_result": heal_result,
        "message": msg,
    }
    operation_logs.write_operation_log(
        db,
        module="strm_health",
        action="health_check",
        status=status,
        summary=msg,
        detail={"checked": checked, "healthy": healthy, "broken": len(broken_items), "healed": healed},
    )
    return out
