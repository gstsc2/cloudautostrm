"""F-039 STRM 死链巡检与一键自愈：校验 .strm 目标路径是否在 lsdir 缓存或本地 dl302 可达，支持自动重建。"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.dl302_setting import DL302Setting
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import operation_logs
from app.services.dl302_settings import load_dl302_config
from app.services.dl302_strm import is_cloudautostrm_owned_strm_url, rebuild_dl302_strm, run_strm_sync
from app.services.dl302_strm_parts.manifest_store import compute_rel_path_hash, get_manifest_url_hashes_by_hash

logger = logging.getLogger(__name__)


_IGNORED_DIR_NAMES = frozenset({"_artifacts-backup"})


def _iter_active_strm_files(root: Path) -> Iterator[Path]:
    """遍历有效 STRM 文件，自动跳过 `.trash/`、`_artifacts-backup/`、所有隐藏目录及软链。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".")
            and d.lower() not in _IGNORED_DIR_NAMES
            and not (Path(dirpath) / d).is_symlink()
        )
        for fname in sorted(filenames):
            if not fname.lower().endswith(".strm") or fname.startswith("."):
                continue
            cand = Path(dirpath) / fname
            if cand.is_symlink():
                continue
            yield cand


def _account_files(db: Session, root: Path, account_id: int, prefix_url: str, mode: str) -> Iterator[Path]:
    """Check ownership before sampling. Legacy files may only have a URL anchor."""
    files = _iter_active_strm_files(root)
    while batch := list(islice(files, 400)):
        paths = {sf: sf.relative_to(root).as_posix() for sf in batch}
        owners: dict[str, int | None] = {}
        get_manifest_url_hashes_by_hash(
            db, root_dir=root, mode=mode, owners=owners,
            hash_to_rel={compute_rel_path_hash(rel): rel for rel in paths.values()},
        )
        for sf, rel in paths.items():
            if owners.get(rel) is not None:
                if owners[rel] == account_id:
                    yield sf
                continue
            try:
                with sf.open(encoding="utf-8", errors="ignore") as f:
                    url = f.readline(8192).strip()
                if (is_cloudautostrm_owned_strm_url(url, prefix_url=prefix_url)
                        and parse_qs(urlsplit(url).query).get("aid") == [str(account_id)]):
                    yield sf
            except (OSError, ValueError) as exc:
                logger.debug("无法确认 STRM 归属，已跳过 (%s)", type(exc).__name__)


def _extract_media_rel_from_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    path = unquote(urlsplit(text).path or "")
    return path.strip()


def _load_cached_media_names(db: Session, account_id: int | None) -> tuple[set[str], bool]:
    """Return normalized names and whether any cache rows existed, even if all names were blank."""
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
                DriveAccountLsdirCache.account_id == account_id if account_id is not None else True,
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
    return cached_names, use_cache_check


def run_strm_health_check(
    db: Session,
    *,
    strm_root: str | Path | None = None,
    account_id: int | None = None,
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
            "account_id": account_id,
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

    cached_names, use_cache_check = _load_cached_media_names(db, account_id)
    max_limit = max(1, min(5000, int(limit)))
    prefix_url = str(cfg.get("strm_prefix_url") or "").strip()
    mode = str(cfg.get("strm_mode") or "auto")
    files = _iter_active_strm_files(root) if account_id is None else _account_files(db, root, account_id, prefix_url, mode)
    checked = 0
    healthy = 0
    skipped_external = 0
    broken_items: list[dict[str, Any]] = []

    for sf in islice(files, max_limit):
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

        try:
            parsed = urlsplit(target_url)
        except ValueError:
            parsed = None
        if not parsed or parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            broken_items.append({"rel_path": rel, "strm_path": rel, "url": target_url[:200], "reason": "非法目标 URL"})
            continue

        # 仅对本系统 /dl2/（或历史 /dl/）归属的 .strm 做本地网盘缓存核对，避免误报共存 OpenList/CD2 等外部工具文件
        if not is_cloudautostrm_owned_strm_url(target_url, prefix_url=prefix_url):
            skipped_external += 1
            healthy += 1
            continue

        url_path = _extract_media_rel_from_url(target_url)
        fname = url_path.rsplit("/", 1)[-1].lower() if url_path else ""
        if use_cache_check and fname and fname not in cached_names:
            broken_items.append(
                {
                    "rel_path": rel,
                    "strm_path": rel,
                    "url": target_url[:200],
                    "reason": "网盘目录缓存中未找到对应文件（可能已在网盘删除或尚未刷新缓存）",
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
            if account_id is None:
                heal_result = rebuild_dl302_strm(db, trigger="strm_health.auto_heal")
            else:
                heal_result = run_strm_sync(db, account_ids=[account_id], mode="full", refresh_first=False,
                                            prune_orphans=False, trigger="strm_health.auto_heal")
            healed = bool(heal_result.get("ok"))
        except Exception as exc:
            heal_result = {"ok": False, "message": str(exc)}

    status = "success" if not broken_items else ("partial" if healed else "failed")
    ext_note = f"（已跳过 {skipped_external} 个外部工具 .strm）" if skipped_external > 0 else ""
    msg = (
        f"STRM 坏链检查完成：共检查 {checked} 个，正常 {healthy} 个，异常 {len(broken_items)} 个"
        + ext_note
        + ("（已触发重建修复）" if healed else "")
    )
    out = {
        "ok": True,
        "account_id": account_id,
        "strm_root": str(root),
        "checked": checked,
        "healthy": healthy,
        "skipped_external": skipped_external,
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
