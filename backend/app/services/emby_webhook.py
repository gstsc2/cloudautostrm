"""v2.26.0 / B 方案：Emby webhook 入口（默认关闭 + 多重护栏）。

为什么需要护栏：Emby 的 `library.deleted` 事件在两种情况下都会发——

1. 用户在 Emby 里手动删了条目；
2. 我们自己 prune 掉 `.strm` 后，Emby 扫库发现文件没了。

第 2 种若也触发删网盘，就会形成「我们清 `.strm` → Emby 报删除 → 删网盘源文件」的
不可逆误删链。因此本模块的核心判据是：

    收到事件时，先在本地找到同名 `.strm`：
      · 还在  → 用户在 Emby 里主动删的条目（文件没动过）→ 允许联动；
      · 不在  → 我们自己扫库导致 → 跳过，绝不删网盘。

另外三道护栏：总开关默认关闭、按作品 10 分钟去抖、网盘侧只做回收站/软删除
（`permanent` 永远传 False）、支持 `dry_run` 预演模式。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.strm_scrape import StrmScrapeItem
from app.services import operation_logs
from app.services.dl302_strm import load_effective_strm_config
from app.services.library_delete import delete_work
from app.services.media_sync_hooks import prune_dead_strm_scrape_items
from app.services.system_settings import get_or_create_system_config

logger = logging.getLogger(__name__)

CONFIG_KEY = "emby_webhook"
DEFAULT_DEBOUNCE_SECONDS = 600
_DEBOUNCE_LOCK = threading.Lock()
_LAST_SEEN: dict[str, float] = {}
_LAST_EVENT: dict[str, Any] | None = None
_VALID_MODES = {"clean_cache_only", "trash_drive"}


def _defaults() -> dict[str, Any]:
    return {
        "enabled": False,
        "token": "",
        "mode": "clean_cache_only",
        "library_ids": [],
        "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS,
        "dry_run": True,
    }


def _record_last_event(*, event: str, action: str, detail: str, work_path: str = "") -> None:
    global _LAST_EVENT
    _LAST_EVENT = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "event": str(event or ""),
        "action": str(action or ""),
        "detail": str(detail or "")[:300],
        "work_path": str(work_path or ""),
    }


def get_emby_webhook_config(db: Session) -> dict[str, Any]:
    item = get_or_create_system_config(db, config_key=CONFIG_KEY)
    raw = item.config_json or {}
    try:
        import json

        payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception as exc:
        logger.debug("emby_webhook config parse failed: %s", exc)
        payload = {}
    cfg = _defaults()
    cfg.update({k: payload.get(k, cfg[k]) for k in cfg})
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["dry_run"] = bool(cfg.get("dry_run", True))
    cfg["token"] = str(cfg.get("token") or "")
    raw_mode = str(payload.get("mode") or "").strip().lower()
    if raw_mode in _VALID_MODES:
        cfg["mode"] = raw_mode
    elif payload and "mode" not in payload and payload.get("enabled"):
        # 向后兼容旧版已启用配置
        cfg["mode"] = "trash_drive"
    else:
        cfg["mode"] = "clean_cache_only"
    ids = cfg.get("library_ids") or []
    cfg["library_ids"] = [str(x) for x in ids if str(x or "").strip()]
    try:
        cfg["debounce_seconds"] = max(0, int(cfg.get("debounce_seconds") or DEFAULT_DEBOUNCE_SECONDS))
    except (TypeError, ValueError):
        cfg["debounce_seconds"] = DEFAULT_DEBOUNCE_SECONDS
    return cfg


def update_emby_webhook_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    import json

    item = get_or_create_system_config(db, config_key=CONFIG_KEY)
    cfg = get_emby_webhook_config(db)
    for key in ("enabled", "token", "mode", "library_ids", "debounce_seconds", "dry_run"):
        if key in (payload or {}):
            cfg[key] = payload[key]
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["dry_run"] = bool(cfg.get("dry_run"))
    cfg["token"] = str(cfg.get("token") or "").strip()
    mode_val = str(cfg.get("mode") or "clean_cache_only").strip().lower()
    cfg["mode"] = mode_val if mode_val in _VALID_MODES else "clean_cache_only"
    cfg["library_ids"] = [str(x).strip() for x in (cfg.get("library_ids") or []) if str(x or "").strip()]
    try:
        cfg["debounce_seconds"] = max(0, int(cfg.get("debounce_seconds") or DEFAULT_DEBOUNCE_SECONDS))
    except (TypeError, ValueError):
        cfg["debounce_seconds"] = DEFAULT_DEBOUNCE_SECONDS
    item.config_json = json.dumps(cfg, ensure_ascii=False)
    db.add(item)
    db.commit()
    return cfg


def _masked(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(cfg)
    token = out.get("token") or ""
    out["token_configured"] = bool(token)
    out["token"] = ("*" * 8 + token[-4:]) if len(token) > 4 else ("*" * 8 if token else "")
    out["last_event"] = _LAST_EVENT
    return out


_GENERIC_SEASON_DIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|specials?|sp|ova|oad|第[0-9一二三四五六七八九十百]+季|cd\d+|disc\s*\d+|part\s*\d+)$",
    re.I,
)


def _norm_slash(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text


def _required_rel_suffix_no_ext(raw_path: str) -> str | None:
    """提取至少 2 段（若父目录是 Season xx 等泛化目录则至少 3 段）的无后缀相对路径（小写）。"""
    norm = _norm_slash(raw_path).strip("/")
    segs = [s for s in norm.split("/") if s]
    if len(segs) < 2:
        return None
    segs[-1] = Path(segs[-1]).stem
    if not segs[-1]:
        return None
    if _GENERIC_SEASON_DIR_RE.match(segs[-2]):
        if len(segs) < 3:
            return None
        return "/".join(s.lower() for s in segs[-3:])
    return "/".join(s.lower() for s in segs[-2:])


def _find_strm_for_name(root: Path, name: str) -> Path | None:
    """按裸文件名查唯一 .strm（命中 >1 条存在跨作品歧义时返回 None）。"""
    if not name or "/" in name or "\\" in name:
        return None
    hits: list[Path] = []
    try:
        for p in root.rglob("*.strm"):
            if p.is_file() and p.name == name:
                hits.append(p)
                if len(hits) > 1:
                    return None
    except OSError as exc:  # pragma: no cover
        logger.warning("按文件名查 .strm 失败 name=%s err=%s", name, exc)
        return None
    return hits[0] if len(hits) == 1 else None


def _find_strm_for_event(
    root: Path,
    *,
    raw_path: str,
    name: str,
    path_mappings: list[dict[str, Any]] | None = None,
) -> tuple[Path | None, str | None]:
    """优先按 Emby Item.Path 多级相对路径定位 .strm；命中 >1 条一律触发歧义保护跳过。"""
    resolved_root = root.resolve()

    # 1) 优先尝试显式路径映射（emby_prefix -> local_prefix）
    norm_raw = _norm_slash(raw_path)
    if norm_raw and isinstance(path_mappings, list):
        for m in path_mappings:
            if not isinstance(m, dict):
                continue
            emby_pre = _norm_slash(str(m.get("emby_prefix") or "")).rstrip("/")
            local_pre = _norm_slash(str(m.get("local_prefix") or "")).rstrip("/")
            if not emby_pre or not local_pre:
                continue
            if norm_raw.startswith(emby_pre + "/") or norm_raw == emby_pre:
                rel_tail = norm_raw[len(emby_pre) :].lstrip("/")
                cand = (Path(local_pre) / rel_tail).resolve()
                try:
                    cand.relative_to(resolved_root)
                except ValueError as exc:
                    logger.debug("emby_webhook path mapping outside strm root %s: %s", cand, exc)
                    continue
                if cand.is_file() and cand.suffix.lower() == ".strm":
                    return cand, None

    # 2) 按 Item.Path 多级相对路径后缀匹配（作品目录/季/文件名.strm）
    segs = [s for s in norm_raw.strip("/").split("/") if s] if norm_raw else []
    if len(segs) >= 2 and segs[-1].lower().endswith(".strm"):
        req_min = 3 if _GENERIC_SEASON_DIR_RE.match(segs[-2]) else 2
        if len(segs) >= req_min:
            target_suffix = "/".join(s.lower() for s in segs[-req_min:])
            hits: list[Path] = []
            try:
                for p in root.rglob("*.strm"):
                    if not p.is_file():
                        continue
                    try:
                        rel_str = "/".join(p.relative_to(root).parts).lower()
                    except ValueError as exc:
                        logger.debug("emby_webhook relative_to skipped %s: %s", p, exc)
                        continue
                    if rel_str == target_suffix or rel_str.endswith("/" + target_suffix):
                        hits.append(p)
                        if len(hits) > 2:
                            break
            except OSError as exc:  # pragma: no cover
                logger.warning("按多级路径查 .strm 失败 path=%s err=%s", raw_path, exc)
            if len(hits) == 1:
                return hits[0], None
            if len(hits) > 1:
                return None, f"路径后缀 {target_suffix} 命中多条 .strm（>{len(hits) - 1}），触发歧义保护已安全跳过"
            return None, None

    # 3) 仅当事件完全无父目录信息时才按裸名兜底，且命中 >1 条强制跳过
    if name and "/" not in name and "\\" not in name:
        hits = []
        try:
            for p in root.rglob("*.strm"):
                if p.is_file() and p.name == name:
                    hits.append(p)
                    if len(hits) > 1:
                        return None, f"全库命中多条同名 .strm（{name}），存在跨作品歧义，已安全跳过"
        except OSError as exc:  # pragma: no cover
            logger.warning("按文件名查 .strm 失败 name=%s err=%s", name, exc)
            return None, None
        return (hits[0], None) if len(hits) == 1 else (None, None)

    return None, None


def _work_dir_of(root: Path, strm_path: Path) -> Path:
    try:
        rel_parts = strm_path.relative_to(root).parts
    except ValueError:
        return strm_path.parent
    # 结构：分类/子类/作品/Season xx/文件.strm → 作品目录
    if len(rel_parts) >= 4:
        return root.joinpath(*rel_parts[: len(rel_parts) - 2])
    return strm_path.parent


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _cleanup_matching_monitor_records(
    db: Session,
    *,
    root: Path,
    strm_path: Path | None,
    raw_path: str,
) -> int:
    """按精确多级相对路径后缀清理 MonitorFileRecord，严禁对裸文件名执行宽泛 LIKE %stem%。"""
    suffixes: set[str] = set()
    if strm_path is not None:
        try:
            rel_s = "/".join(strm_path.relative_to(root).parts)
            suf = _required_rel_suffix_no_ext(rel_s)
            if suf:
                suffixes.add(suf)
        except ValueError as exc:
            logger.debug("emby_webhook strm relative_to failed %s: %s", strm_path, exc)
    if raw_path:
        suf_raw = _required_rel_suffix_no_ext(raw_path)
        if suf_raw:
            suffixes.add(suf_raw)
    if not suffixes:
        return 0

    def _path_matches_suffix(candidate_path: str | None) -> bool:
        norm = _norm_slash(str(candidate_path or "")).strip("/")
        if not norm:
            return False
        segs = [s for s in norm.split("/") if s]
        if len(segs) < 2:
            return False
        segs[-1] = Path(segs[-1]).stem
        cand_no_ext = "/".join(s.lower() for s in segs)
        for suf in suffixes:
            if cand_no_ext == suf or cand_no_ext.endswith("/" + suf):
                return True
        return False

    # 用完整文件名 stem 先缩小候选举，再在 Python 侧严格校验多级目录后缀
    last_stems = {s.rsplit("/", 1)[-1] for s in suffixes if "/" in s}
    like_conds = []
    for st in last_stems:
        if st:
            esc = _escape_like(st)
            like_conds.append(MonitorFileRecord.dest_path.like(f"%{esc}%", escape="\\"))
            like_conds.append(MonitorFileRecord.rel_path.like(f"%{esc}%", escape="\\"))
            like_conds.append(MonitorFileRecord.plan_json.like(f"%{esc}%", escape="\\"))
    if not like_conds:
        return 0

    candidates = db.execute(select(MonitorFileRecord).where(or_(*like_conds)).limit(500)).scalars().all()
    matched_ids: list[int] = []
    for rec in candidates:
        hit = _path_matches_suffix(rec.dest_path) or _path_matches_suffix(rec.rel_path)
        if not hit and rec.plan_json:
            try:
                pj = json.loads(rec.plan_json)
                if isinstance(pj, dict):
                    hit = _path_matches_suffix(pj.get("target_path")) or _path_matches_suffix(pj.get("dest_path"))
            except (ValueError, TypeError):
                hit = False
        if hit:
            matched_ids.append(int(rec.id))

    if not matched_ids:
        return 0
    res_mfr = db.execute(delete(MonitorFileRecord).where(MonitorFileRecord.id.in_(matched_ids)))
    return int(res_mfr.rowcount or len(matched_ids))


def _resolve_drive_path_checked(
    db: Session,
    work_rel_parts: tuple[str, ...],
) -> tuple[str | None, str | None, str | None]:
    """用 lsdir 缓存把「分类/子类/作品」翻译成唯一网盘绝对路径 + 账号名；跨账号/多路径命中 >1 条触发歧义保护。"""
    if not work_rel_parts:
        return None, None, None
    suffix = "/" + "/".join(work_rel_parts)
    escaped_suffix = _escape_like(suffix)
    rows = db.execute(
        select(DriveAccountLsdirCache)
        .where(
            DriveAccountLsdirCache.is_dir.is_(True),
            DriveAccountLsdirCache.full_path.like("%" + escaped_suffix, escape="\\"),
        )
        .limit(20)
    ).scalars().all()

    exact: dict[tuple[int, str], DriveAccountLsdirCache] = {}
    for r in rows:
        fp = str(r.full_path or "")
        if fp == suffix or fp.endswith(suffix):
            exact[(int(r.account_id), fp)] = r
    if not exact:
        return None, None, None
    if len(exact) > 1:
        return (
            None,
            None,
            f"跨账号或多目录命中 {len(exact)} 条同名路径（{suffix}），触发歧义保护已安全跳过网盘删除",
        )
    row = next(iter(exact.values()))
    account = db.execute(select(DriveAccount).where(DriveAccount.id == int(row.account_id))).scalars().first()
    if account is None:
        return None, None, None
    return str(row.full_path), str(account.name), None


def _resolve_drive_path(db: Session, work_rel_parts: tuple[str, ...]) -> tuple[str, str] | None:
    drive_path, account_name, _ambig = _resolve_drive_path_checked(db, work_rel_parts)
    if drive_path and account_name:
        return drive_path, account_name
    return None


def _debounced(key: str, window: int) -> bool:
    if window <= 0:
        return False
    now = time.time()
    with _DEBOUNCE_LOCK:
        last = _LAST_SEEN.get(key, 0.0)
        if now - last < window:
            return True
        _LAST_SEEN[key] = now
        # 简单清理，避免字典无限增长
        if len(_LAST_SEEN) > 512:
            for k, ts in list(_LAST_SEEN.items()):
                if now - ts > max(window, 3600):
                    _LAST_SEEN.pop(k, None)
    return False


def handle_emby_event(db: Session, payload: dict[str, Any], *, token: str) -> dict[str, Any]:
    """处理一条 Emby webhook 事件（返回体永远给 200，避免 Emby 反复重投）。"""
    cfg = get_emby_webhook_config(db)
    if not cfg["enabled"]:
        return {"ok": True, "action": "ignored", "reason": "功能未启用（设置页 → Emby webhook）"}
    expected = str(cfg.get("token") or "")
    if not expected or not hmac.compare_digest(str(token or ""), expected):
        return {"ok": False, "action": "rejected", "reason": "token 不匹配"}

    event = str((payload or {}).get("Event") or "").strip()
    if event not in {"library.deleted", "item.deleted"}:
        return {"ok": True, "action": "ignored", "reason": f"非删除事件：{event or '(空)'}"}

    item = (payload or {}).get("Item") or {}
    allowed_lib_ids = {str(x).strip() for x in (cfg.get("library_ids") or []) if str(x or "").strip()}
    if allowed_lib_ids:
        event_lib_ids: set[str] = set()
        for k in ("LibraryId", "ParentId", "CollectionId", "FolderId"):
            v = item.get(k) or (payload or {}).get(k)
            if v is not None and str(v).strip():
                event_lib_ids.add(str(v).strip())
        for folder in ((payload or {}).get("Folders") or item.get("Folders") or []):
            if isinstance(folder, dict) and folder.get("Id"):
                event_lib_ids.add(str(folder["Id"]).strip())
            elif folder:
                event_lib_ids.add(str(folder).strip())
        if not (event_lib_ids & allowed_lib_ids):
            return {
                "ok": True,
                "action": "ignored",
                "reason": "事件不属于允许的 library_ids 白名单，已跳过",
            }
    raw_path = str(item.get("Path") or (payload or {}).get("Path") or "").strip()
    name = str(item.get("FileName") or (raw_path.rsplit("/", 1)[-1] if raw_path else "") or "").strip()

    cfg_strm = load_effective_strm_config(db)
    root = Path(str(cfg.get("strm_root_override") or cfg_strm.get("strm_root_dir") or "/strm"))

    strm_path, strm_ambig_reason = _find_strm_for_event(
        root,
        raw_path=raw_path,
        name=name,
        path_mappings=cfg.get("path_mappings") if isinstance(cfg.get("path_mappings"), list) else None,
    )
    mode = str(cfg.get("mode") or "clean_cache_only").strip().lower()
    dry_run = bool(cfg.get("dry_run", True))

    if strm_ambig_reason:
        _record_last_event(event=event, action="skipped", detail=strm_ambig_reason)
        return {
            "ok": True,
            "action": "skipped",
            "mode": mode,
            "reason": strm_ambig_reason,
            "cleaned_scrape": 0,
            "cleaned_records": 0,
        }

    if strm_path is None:
        # 文件已不在 → 绝不删网盘（安全护栏），但按精确多级路径后缀同步清理残留刮削索引与历史台账
        cleaned_scrape = 0
        cleaned_records = 0
        if not dry_run:
            try:
                cleaned_scrape = prune_dead_strm_scrape_items(db, strm_root=root)
                cleaned_records = _cleanup_matching_monitor_records(
                    db,
                    root=root,
                    strm_path=None,
                    raw_path=raw_path,
                )
                if cleaned_scrape or cleaned_records:
                    db.commit()
            except Exception as exc:
                logger.debug("emby_webhook cleanup missing strm records failed: %s", exc)
        reason = f"本地已无 {name or '(缺少文件名)'} 对应 .strm（安全跳过网盘删除；清理失效索引 {cleaned_scrape} / 台账 {cleaned_records}）"
        _record_last_event(event=event, action="skipped", detail=reason)
        return {
            "ok": True,
            "action": "skipped",
            "mode": mode,
            "reason": reason,
            "cleaned_scrape": cleaned_scrape,
            "cleaned_records": cleaned_records,
        }

    work_dir = _work_dir_of(root, strm_path)
    try:
        work_rel_parts = work_dir.relative_to(root).parts
    except ValueError:
        work_rel_parts = ()
    if len(work_rel_parts) < 2:
        reason = f"作品目录层级过浅，跳过：{work_dir}"
        _record_last_event(event=event, action="skipped", detail=reason)
        return {"ok": True, "action": "skipped", "reason": reason}

    # 模式 1（安全推荐）：clean_cache_only — 仅清理本地 .strm/刮削索引/历史整理台账，不动网盘原文件
    if mode == "clean_cache_only":
        if _debounced(f"cache:{work_dir}", int(cfg.get("debounce_seconds") or 0)):
            return {"ok": True, "action": "debounced", "reason": f"{work_dir.name} 在去抖窗口内已处理过"}
        removed_strm = 0
        cleaned_scrape = 0
        cleaned_records = 0
        if not dry_run:
            try:
                if strm_path.is_file():
                    strm_path.unlink()
                    removed_strm = 1
                for suf in (".nfo", "-thumb.jpg", "-mediainfo.json"):
                    side = strm_path.with_name(strm_path.stem + suf)
                    if side.is_file():
                        side.unlink()
            except OSError as exc:
                logger.debug("emby_webhook remove local strm failed: %s", exc)
            cleaned_scrape = prune_dead_strm_scrape_items(db, strm_root=root)
            cleaned_records = _cleanup_matching_monitor_records(
                db,
                root=root,
                strm_path=strm_path,
                raw_path=raw_path,
            )
            db.commit()
        msg = (
            f"Emby 删除仅清本地同步（{'预演' if dry_run else '已执行'}）：{strm_path.name}，"
            f"清 STRM {removed_strm} / 索引 {cleaned_scrape} / 台账 {cleaned_records}（未动网盘）"
        )
        _record_last_event(event=event, action="cleaned_local", detail=msg, work_path=str(work_dir))
        return {
            "ok": True,
            "action": "cleaned_local",
            "mode": mode,
            "dry_run": dry_run,
            "removed_strm": removed_strm,
            "cleaned_scrape": cleaned_scrape,
            "cleaned_records": cleaned_records,
            "message": msg,
        }

    drive_path, account_name, ambig_reason = _resolve_drive_path_checked(db, work_rel_parts)
    if ambig_reason:
        _record_last_event(event=event, action="skipped", detail=ambig_reason)
        return {
            "ok": True,
            "action": "skipped",
            "mode": mode,
            "reason": ambig_reason,
        }
    if not drive_path or not account_name:
        reason = f"缓存里找不到网盘路径（{'/'.join(work_rel_parts)}），请先刷新 lsdir 缓存"
        _record_last_event(event=event, action="skipped", detail=reason)
        return {
            "ok": True,
            "action": "skipped",
            "reason": reason,
        }

    if _debounced(drive_path, int(cfg.get("debounce_seconds") or 0)):
        return {"ok": True, "action": "debounced", "reason": f"{drive_path} 在去抖窗口内已处理过", "work_path": drive_path}

    try:
        result = delete_work(
            db,
            work_path=drive_path,
            account_name=account_name,
            dry_run=dry_run,
            permanent=False,  # 硬性红线：webhook 永不做永久删除
            refresh_emby=True,
            deleted_by="emby_webhook",
            trigger="emby_webhook",
        )
    except Exception as exc:
        logger.warning("Emby webhook 删除失败 work=%s err=%s", drive_path, exc)
        operation_logs.write_operation_log(
            db,
            module="emby_webhook",
            action="library.deleted",
            status="failed",
            trigger="emby_webhook",
            target_type="drive_path",
            target_id=drive_path,
            target_name=work_dir.name,
            summary=f"Emby 删除联动失败：{work_dir.name}",
            detail={"account": account_name, "error": str(exc)[:400]},
            error_message=str(exc)[:1000],
        )
        db.commit()
        _record_last_event(event=event, action="failed", detail=str(exc)[:200], work_path=drive_path)
        return {"ok": False, "action": "failed", "reason": str(exc)[:300], "work_path": drive_path}

    _record_last_event(
        event=event,
        action="deleted",
        detail=str(result.get("message") or f"已移入网盘回收站：{work_dir.name}"),
        work_path=drive_path,
    )
    return {
        "ok": True,
        "action": "deleted",
        "mode": mode,
        "dry_run": dry_run,
        "work_path": drive_path,
        "account": account_name,
        "message": result.get("message"),
        "drive": {k: (result.get("drive") or {}).get(k) for k in ("trashed_count", "soft_deleted_count", "message")},
    }


def masked_config(db: Session) -> dict[str, Any]:
    return _masked(get_emby_webhook_config(db))


__all__ = [
    "CONFIG_KEY",
    "get_emby_webhook_config",
    "update_emby_webhook_config",
    "handle_emby_event",
    "masked_config",
]
