"""Bounded, read-only coordinate checks. Finish the entire DB stage before network I/O."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import asdict
import logging
import os
from pathlib import Path, PurePosixPath
import random
import time
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only, raiseload

from app.core.errors import bad_request, not_found
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.models.media_post import ExternalMediaTarget as Target
from app.services.dl302_strm_parts.manifest_paths import effective_manifest_rel_path
from app.models.strm_manifest_entry import StrmManifestEntry as Manifest
from app.models.strm_scrape import StrmScrapeItem
from app.schemas.coordinate_broker import (
    AccountMapping, CloudCoordOut, CoordMappingsOut, CoordProbeIn, CoordProbeItem, CoordProbeOut,
    CoordTranslateIn, CoordTranslateOut, MappingRecommendationOut, MediaCoordOut, StrmCoordOut, TargetMapping,
)
from app.services import coordinate_broker as broker, core_client
from app.services.coordinate_broker import safe_reason
from app.services.dl302_strm import _ANCHOR_SKIP_DRIVE_TYPES, load_effective_strm_config
from app.services.dl302_strm_parts.manifest_store import compute_strm_root_key
from app.services.media_post.drivers.emby import Emby
from app.services.media_post.emby_sync import get_cached_emby_virtual_folders

logger = logging.getLogger(__name__)
_IO = ThreadPoolExecutor(max_workers=6, thread_name_prefix="coordinate-check")
_SUPPORTED = {"emby", "jellyfin"}


def _bounded(deadline: float, fn, *args, **kwargs):
    """Bound wall time as well as the driver's per-socket timeout (DNS, retries and redirects)."""
    remaining = min(5.0, deadline - time.monotonic())
    if remaining <= 0:
        return None
    future = _IO.submit(fn, *args, timeout=remaining, **kwargs)
    try:
        return future.result(timeout=remaining)
    except TimeoutError:
        future.cancel()
        return None
    except Exception as exc:
        logger.debug("Coordinate check unavailable: %s", safe_reason(exc))
        return None


def _targets(db: Session, target_id: int | None = None, *, credentials: bool = True) -> list[Target]:
    columns = [Target.id, Target.name, Target.kind, Target.path_prefix, Target.extra_config_json]
    if credentials:
        columns.extend([Target.url, Target.token])
    query = select(Target).options(load_only(*columns), raiseload("*")).order_by(Target.id)
    rows = list(db.scalars(query.where(Target.id == target_id if target_id is not None else Target.enabled.is_(True))))
    if target_id is not None and not rows:
        raise not_found("COORD_BROKER_TARGET_NOT_FOUND", "找不到指定的媒体库目标")
    return rows


def _rules(target: Target) -> list[dict[str, str]]:
    return [
        {"from_prefix": src, "to_prefix": dst}
        for src, dst in broker.parse_strm_path_map(broker.target_extra(target).get("strm_path_map"))
    ]


def mappings() -> CoordMappingsOut:
    with session_scope(auto_commit=False) as db:
        cfg = load_effective_strm_config(db, create_if_missing=False)
        targets = [
            TargetMapping(target_id=t.id, name=t.name, kind=t.kind, path_prefix=t.path_prefix or "",
                          strm_path_map=_rules(t))
            for t in _targets(db, credentials=False)
        ]
        accounts = []
        for account in db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.id)):
            sub, scan, cache = broker.account_offsets(account)
            accounts.append(AccountMapping(
                account_id=account.id, account_name=account.name, drive_type=account.drive_type,
                strm_output_subdir=sub, scan_roots=scan, cache_roots=cache,
            ))
    try:
        prefix = urlsplit(cfg.get("strm_prefix_url") or "").path
    except ValueError as exc:
        logger.debug("Invalid STRM prefix: %s", safe_reason(exc))
        prefix = ""
    return CoordMappingsOut(
        strm_root_dir=cfg.get("strm_root_dir") or "/strm", strm_prefix_url=prefix,
        strm_mode=cfg["strm_mode"], strm_layout=cfg["strm_layout"], dl2_strm_drives=cfg["dl2_strm_drives"],
        targets=targets, accounts=accounts,
    )


def _invalid():
    return bad_request("COORD_BROKER_INVALID_PATH", "路径无效或超出 STRM 根目录")


def _relative(path: str, root: Path, *, allow_absolute: bool = False) -> str:
    rel = path.replace("\\", "/")
    if allow_absolute:
        rel = rel.removeprefix(root.as_posix().rstrip("/") + "/")
    if not broker.valid_relative_path(rel) or not rel.lower().endswith(".strm"):
        raise _invalid()
    try:
        dest = root / rel
        if dest.is_symlink() or not dest.resolve().is_relative_to(root.resolve()):
            raise _invalid()
    except (ValueError, RuntimeError, OSError) as exc:
        raise _invalid() from exc
    return rel


def _cloud_paths(
    db: Session, payload: CoordTranslateIn, cfg: dict, root: Path, deadline: float,
) -> tuple[str | None, str]:
    path = "/" + payload.path.replace("\\", "/").lstrip("/")
    if not broker.valid_relative_path(path[1:]):
        raise _invalid()
    query = (
        select(DriveAccount, Cache.fid).join(Cache, Cache.account_id == DriveAccount.id)
        .where(DriveAccount.enabled.is_(True), Cache.full_path == path, Cache.is_dir.is_(False))
    )
    if payload.account_id:
        query = query.where(DriveAccount.id == payload.account_id)
    rows = db.execute(query.limit(2)).all()
    if len(rows) != 1:
        return None, "ambiguous_skip" if rows else "transient_error"
    account, fid = rows[0]
    paths = broker.cloud_to_strm_candidates(account, path, cfg)
    projected = set(paths)
    if fid:
        paths.extend(db.scalars(select(StrmScrapeItem.rel_path).where(StrmScrapeItem.source_fid == fid).limit(20)))
    matches = []
    for rel in dict.fromkeys(paths):
        if not rel or not broker.valid_relative_path(rel) or not (root / rel).is_file():
            continue
        anchor = broker.read_strm_anchor(root / rel, strm_root=root, url_token=cfg.get("dl2_url_token"))
        if anchor and anchor.verified and anchor.account_id == account.id and anchor.fid == fid:
            return rel, ""
        if not anchor and rel in projected:
            matches.append(rel)
    if fid and not matches:
        # A move may predate scraping. Only a matching signed identity can recover the old filename.
        for rel in _samples(db, root, cfg["strm_mode"], 20, deadline):
            if time.monotonic() >= deadline:
                break
            anchor = broker.read_strm_anchor(root / rel, strm_root=root, url_token=cfg.get("dl2_url_token"))
            if anchor and anchor.verified and anchor.account_id == account.id and anchor.fid == fid:
                return rel, ""
    if len(matches) > 1:
        return None, "ambiguous_skip"
    return (matches[0], "") if matches else (None, "transient_error")


def _coordinates(
    db: Session, cfg: dict, root: Path, rel: str, targets: list[Target],
) -> CoordTranslateOut:
    file = root / rel
    try:
        exists = file.is_file()
    except OSError as exc:
        logger.debug("STRM stat failed: %s", safe_reason(exc))
        exists = None
    anchor = broker.read_strm_anchor(file, strm_root=root, url_token=cfg.get("dl2_url_token")) if exists else None
    cloud, reason = broker.resolve_cloud_target(db, strm_rel_path=rel, anchor=anchor, strm_cfg=cfg)
    status = "verified" if anchor and anchor.verified else "invalid" if anchor else "missing"
    if not anchor and cloud and cloud.drive_type in _ANCHOR_SKIP_DRIVE_TYPES:
        status = "skipped_drive"
    media = broker.map_strm_to_media_paths(rel, targets=targets, strm_root=root.as_posix())
    return CoordTranslateOut(
        ok=bool(cloud and exists),
        cloud=CloudCoordOut(
            account_id=cloud.account_id, account_name=cloud.account_name, full_path=cloud.full_path,
            drive_type=cloud.drive_type, fid_present=bool(cloud.fid), state=cloud.state,
        ) if cloud else None,
        strm=StrmCoordOut(rel_path=rel, exists=exists, anchor=status),
        media=[MediaCoordOut(**asdict(m), in_virtual_folder=None) for m in media],
        confidence=cloud.basis if cloud else "ambiguous" if reason == "ambiguous_skip" else "unmapped",
        reasons=[reason] + ([] if exists else [safe_reason("STRM 文件不可用")]),
    )


def _folders(target: Target, deadline: float) -> list[dict] | None:
    if target.kind not in _SUPPORTED:
        return None
    return _bounded(deadline, get_cached_emby_virtual_folders, target.url, target.token)


def _location(path: str, folders: list[dict] | None) -> str | None:
    return next((loc for loc in broker.folder_locations(folders) if broker.path_matches_location(path, loc)), None)


def translate(payload: CoordTranslateIn) -> CoordTranslateOut:
    deadline = time.monotonic() + 8
    with session_scope(auto_commit=False) as db:
        cfg = load_effective_strm_config(db, create_if_missing=False)
        root = Path(cfg.get("strm_root_dir") or "/strm")
        targets = _targets(db, payload.target_id, credentials=payload.check_virtual_folders)
        if payload.source == "cloud":
            rel, reason = _cloud_paths(db, payload, cfg, root, deadline)
        elif payload.source == "media":
            path = broker._norm_path(payload.path)
            if ".." in path.split("/") or "\x00" in path or "://" in path:
                raise _invalid()
            candidates = set()
            for target in targets:
                candidates.update(broker.media_to_strm_paths(path, target=target, strm_root=root.as_posix()))
            rel = next(iter(candidates)) if len(candidates) == 1 else None
            reason = "ambiguous_skip" if candidates else "unmapped"
        else:
            rel = _relative(payload.path, root, allow_absolute=True)
            reason = ""
        if not rel:
            return CoordTranslateOut(ok=False, strm=None, media=[], cloud=None, reasons=[safe_reason(reason)],
                                     confidence="ambiguous" if reason == "ambiguous_skip" else "unmapped")
        result = _coordinates(db, cfg, root, _relative(rel, root), targets)
        if result.cloud and (
            (payload.account_id and result.cloud.account_id != payload.account_id)
            or (payload.source == "cloud" and result.cloud.full_path != "/" + payload.path.replace("\\", "/").lstrip("/"))
        ):
            result.ok, result.cloud, result.confidence = False, None, "unmapped"
            result.reasons = [safe_reason("coordinate_mismatch")]
    if payload.check_virtual_folders:
        for media, target in zip(result.media, targets):
            folders = _folders(target, deadline)
            if folders is not None:
                media.in_virtual_folder = bool(_location(media.path, folders))
            elif len(result.reasons) < 10:
                result.reasons.append(safe_reason(f"{target.name} 未验证媒体库目录"))
    return result


def _samples(db: Session, root: Path, mode: str, limit: int, deadline: float) -> list[str]:
    # Random index seek, never ORDER BY random() on a large manifest.
    query = select(effective_manifest_rel_path(Manifest)).where(
        Manifest.root_key == compute_strm_root_key(root), Manifest.mode == mode,
    ).order_by(Manifest.rel_path_hash)
    pivot = f"{random.getrandbits(64):016x}"
    rows = list(db.scalars(query.where(Manifest.rel_path_hash >= pivot).limit(limit)))
    if len(rows) < limit:
        rows.extend(db.scalars(query.where(Manifest.rel_path_hash < pivot).limit(limit - len(rows))))
    if rows:
        return [p for p in rows if broker.valid_relative_path(p) and p.lower().endswith(".strm")]
    # A fresh library may have no manifest. Cap directory entries, including empty trees.
    pending = [root]
    scanned = 0
    while pending and scanned < 2048 and time.monotonic() < deadline:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > 2048 or time.monotonic() >= deadline:
                        break
                    if entry.is_dir(follow_symlinks=False) and Path(entry.path).resolve().is_relative_to(root.resolve()):
                        pending.append(Path(entry.path))
                    elif entry.name.lower().endswith(".strm") and entry.is_file(follow_symlinks=False):
                        rows.append(Path(entry.path).relative_to(root).as_posix())
        except OSError as exc:
            logger.debug("STRM sample directory unavailable: %s", safe_reason(exc))
    return random.sample(rows, min(len(rows), limit))


def recommendation(target_id: int) -> MappingRecommendationOut:
    deadline = time.monotonic() + 8
    with session_scope(auto_commit=False) as db:
        target = _targets(db, target_id)[0]
        cfg = load_effective_strm_config(db, create_if_missing=False)
        root = Path(cfg.get("strm_root_dir") or "/strm")
        supported = target.kind in _SUPPORTED
        samples = _samples(db, root, cfg["strm_mode"], 50, deadline) if supported else []
    folders = _folders(target, deadline)
    locations = broker.folder_locations(folders)[:50]
    result = broker.recommend_virtual_folder_mapping(
        strm_root=root.as_posix(), sample_rel_dirs=[str(PurePosixPath(p).parent) for p in samples], locations=locations,
    )
    out = MappingRecommendationOut(
        target_id=target.id, supported=supported, fetched=folders is not None, locations=locations,
        current_path_prefix=target.path_prefix or "", current_strm_path_map=_rules(target), **asdict(result),
    )
    if not supported:
        out.reason = safe_reason("仅支持 Emby 和 Jellyfin 的媒体库目录推荐")
    elif folders is None:
        out.reason = safe_reason("未能获取媒体库目录，请检查权限和连接")
    return out


def _item_found(target: Target, path: str, *, timeout: float) -> bool | None:
    plugin = Emby(url=target.url, token=target.token, probe=False)
    response = plugin._emby_request(
        "GET", "/Items", headers=plugin._auth_headers(), timeout=timeout,
        params={"Recursive": "true", "Fields": "Path", "Path": path, "Limit": 20},
    )
    if response.status_code != 200:
        return None
    data = response.json()
    rows = data.get("Items") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows[:20]:
        if isinstance(row, dict) and broker._norm_path(row.get("Path")) == path:
            return True
    if rows or data.get("TotalRecordCount"):
        return None  # A server ignoring Path cannot prove absence on a limited page.
    return False


def _proxy_result(status: dict | None, cfg: dict, target: Target | None, media_path: str, rel: str) -> dict:
    flags = dict.fromkeys(("enabled", "rewrite_playback_info", "path_map_consistent"))
    if not status or status.get("state") == "unreachable":
        return flags
    listeners = status.get("listeners") or []
    url = target.url.rstrip("/") if target else ""
    listener = next((row for row in listeners if str(row.get("port")) == "8097" and
                     (not url or str(row.get("target_url") or "").rstrip("/") == url)), None)
    flags["enabled"] = bool(status.get("enabled") and (listener or "listeners" not in status))
    if not flags["enabled"]:
        return flags
    rewrite = (listener or status).get("rewrite_playback_info")
    flags["rewrite_playback_info"] = rewrite if isinstance(rewrite, bool) else None
    if not target or not media_path:
        return flags
    rules = next((p.get("strm_path_map") for p in cfg.get("proxy_targets", [])
                  if p.get("enabled") and p["target_url"].rstrip("/") == url
                  and p["listen_addr"].endswith(":8097")), None)
    root = broker._norm_path(cfg.get("strm_root_dir"))
    local = broker.apply_strm_path_mapping(media_path, strm_path_map=rules)
    if local == media_path and not local.startswith(root + "/") and "/strm/" in local.lower():
        local = root + local[local.lower().index("/strm/") + 5:]
    flags["path_map_consistent"] = local == f"{root}/{rel}"
    return flags


def _probe_item(
    coord: CoordTranslateOut, cfg: dict, target: Target | None, status: dict | None,
    folders: list[dict] | None, payload: CoordProbeIn, deadline: float,
) -> CoordProbeItem:
    assert coord.strm is not None
    rel = coord.strm.rel_path
    path = coord.media[0].path if coord.media else ""
    proxy = _proxy_result(status, cfg, target, path, rel)
    media = {"state": "unknown", "item_found": None, "matched_location": None, "path": path}
    descriptions = {
        "anchor_invalid": "签名无效或文件无法读取",
        "anchor_account_mismatch": "签名指定的账号不可用或网盘类型不符",
        "ambiguous_skip": "存在多个候选文件或同盘多账号",
        "flat_without_anchor": "平铺布局缺少签名，无法确认云盘文件",
        "confirmed_not_found": "云盘缓存中没有精确匹配的文件",
        "transient_error": "暂时无法核实云盘文件，请刷新目录缓存后重试",
    }
    hints = [descriptions.get(r, r) for r in coord.reasons if r not in {"anchor", "unique_exact_path"}]
    failed = coord.strm.exists is False or coord.strm.anchor == "invalid"
    if payload.check_reverse_proxy:
        if proxy["enabled"] is not True:
            hints.append("请检查 :8097 监听状态和目标地址")
        elif proxy["rewrite_playback_info"] is not True:
            hints.append("未确认播放信息重写已开启")
        if proxy["path_map_consistent"] is False:
            hints.append("反向代理映射与本地 STRM 路径不一致")
    if payload.check_media_server:
        if not target or target.kind not in _SUPPORTED:
            hints.append("没有可检查的 Emby 或 Jellyfin 目标")
        else:
            location = _location(path, folders)
            media["matched_location"] = location
            if folders is not None and not location:
                hints.append("映射路径未命中媒体库目录，请检查推荐映射")
                failed = True
            else:
                if folders is None:
                    hints.append("无法验证媒体库目录")
                found = _bounded(deadline, _item_found, target, path)
                media["item_found"] = found
                if found is None:
                    media["state"] = "transient_error"
                    hints.append("无法确认媒体条目，请检查连接和读取权限")
                else:
                    media["state"] = "exists" if found else "confirmed_not_found"
                    if not found:
                        hints.append("媒体库未收录该路径")
    return CoordProbeItem(
        strm_rel_path=rel, strm=coord.strm, cloud=coord.cloud, reverse_proxy=proxy, media=media,
        verdict="fail" if failed else "warn" if hints else "ok", hints=[safe_reason(h) for h in hints],
    )


def _local_probe(payload: CoordProbeIn, deadline: float):
    with session_scope(auto_commit=False) as db:
        cfg = load_effective_strm_config(db, create_if_missing=False)
        root = Path(cfg.get("strm_root_dir") or "/strm")
        targets = _targets(db, payload.target_id)
        target = next((t for t in targets if t.kind in _SUPPORTED), targets[0] if targets else None)
        paths = payload.strm_rel_paths or _samples(db, root, cfg["strm_mode"], payload.sample_size, deadline)
        coords = []
        for path in paths[:20]:
            if time.monotonic() >= deadline:
                break
            rel = _relative(path, root)
            coords.append(_coordinates(db, cfg, root, rel, [target] if target else []))
    return cfg, target, coords


def probe(payload: CoordProbeIn) -> CoordProbeOut:
    started = time.monotonic()
    deadline = started + 24.95
    items = []
    # Bound slow network filesystems as well as HTTP. A timed-out read never starts a network stage.
    local = _IO.submit(_local_probe, payload, deadline)
    try:
        cfg, target, coords = local.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError:
        local.cancel()
        cfg, target, coords = {}, None, []
    status = _bounded(deadline, core_client.get_reverse_proxy_status) if coords and payload.check_reverse_proxy else None
    folders = _folders(target, deadline) if coords and target and payload.check_media_server else None
    for coord in coords:
        if time.monotonic() >= deadline:
            break
        items.append(_probe_item(coord, cfg, target, status, folders, payload, deadline))
    summary = {key: sum(item.verdict == key for item in items) for key in ("ok", "warn", "fail")}
    elapsed = time.monotonic() - started
    exhausted = elapsed >= deadline - started
    return CoordProbeOut(
        ok=bool(items) and not summary["fail"] and not summary["warn"] and not exhausted, duration_ms=int(elapsed * 1000),
        budget_exhausted=exhausted, summary=summary, items=items,
    )
