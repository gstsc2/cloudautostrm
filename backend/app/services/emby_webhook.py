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

from app.core.path_utils import escape_like as _escape_like

from app.services.coordinate_broker import (
    CoordState, _map_local_strm_path, _norm_slash, read_strm_anchor, resolve_cloud_target, safe_reason,
)
from app.models.monitor_file_record import MonitorFileRecord
from app.services import operation_logs
from app.services.dl302_strm import load_effective_strm_config
from app.services.emby_webhook_deep_delete import (
    handle_deep_delete_event,
    list_recent_webhook_events,
    record_webhook_event,
    try_acquire_delete_debounce,
    validate_emby_webhook_config_dict,
)
from app.services.library_delete import delete_work, detect_scope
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
        "path_mappings": [],
        "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS,
        "dry_run": False,
    }


def _record_last_event(*, event: str, action: str, detail: str, work_path: str = "") -> None:
    global _LAST_EVENT
    _LAST_EVENT = record_webhook_event(event=event, action=action, detail=detail, work_path=work_path)


def get_emby_webhook_config(db: Session) -> dict[str, Any]:
    item = get_or_create_system_config(db, config_key=CONFIG_KEY)
    raw = item.config_json or {}
    try:
        import json

        payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception as exc:
        logger.debug("emby_webhook config parse failed: %s", safe_reason(exc))
        payload = {}
    cfg = _defaults()
    cfg.update({k: payload.get(k, cfg[k]) for k in cfg})
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["dry_run"] = bool(cfg.get("dry_run", False))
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
    cfg_strm = load_effective_strm_config(db)
    override_root = str((payload or {}).get("strm_root_override") or cfg.get("strm_root_override") or "").strip()
    strm_root = Path(override_root or str(cfg_strm.get("strm_root_dir") or "/strm"))
    validated = validate_emby_webhook_config_dict(payload or {}, strm_root=strm_root)
    for key in ("enabled", "token", "mode", "library_ids", "path_mappings", "debounce_seconds", "dry_run"):
        if key in validated and validated[key] is not None:
            cfg[key] = validated[key]
    cfg["token"] = str(cfg.get("token") or "").strip()
    mode_val = str(cfg.get("mode") or "clean_cache_only").strip().lower()
    cfg["mode"] = mode_val if mode_val in _VALID_MODES else "clean_cache_only"
    cfg["library_ids"] = [str(x).strip() for x in (cfg.get("library_ids") or []) if str(x or "").strip()]
    cfg["path_mappings"] = cfg.get("path_mappings") if isinstance(cfg.get("path_mappings"), list) else []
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
    out["recent_events"] = list_recent_webhook_events(10)
    return out


_GENERIC_SEASON_DIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|specials?|sp|ova|oad|第[0-9一二三四五六七八九十百]+季|cd\d+|disc\s*\d+|part\s*\d+)$",
    re.I,
)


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
        logger.warning("按文件名查 .strm 失败 name=%s err=%s", safe_reason(name), safe_reason(exc))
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
    if ".." in norm_raw.split("/") or "\x00" in norm_raw:
        return None, safe_reason("outside_strm_root")
    if norm_raw:
        cand = _map_local_strm_path(raw_path, strm_root=resolved_root, path_mappings=path_mappings or [])
        if cand and cand.suffix.lower() == ".strm":
            return (cand, None) if cand.is_file() else (None, None)

    # 2) 按 Item.Path 多级相对路径后缀匹配（作品目录/季/文件名.strm）
    segs = [s for s in norm_raw.strip("/").split("/") if s] if norm_raw else []
    if len(segs) >= 2 and segs[-1].lower().endswith(".strm"):
        req_min = 3 if _GENERIC_SEASON_DIR_RE.match(segs[-2]) else 2
        if len(segs) >= req_min:
            target_suffix = "/".join(s.lower() for s in segs[-req_min:])
            hits: list[Path] = []
            try:
                for p in root.rglob("*.strm"):
                    if p.is_symlink() or not p.is_file():
                        continue
                    try:
                        rel_str = "/".join(p.relative_to(root).parts).lower()
                    except ValueError as exc:
                        logger.debug("emby_webhook relative_to skipped %s: %s", safe_reason(p), safe_reason(exc))
                        continue
                    if rel_str == target_suffix or rel_str.endswith("/" + target_suffix):
                        hits.append(p)
                        if len(hits) > 2:
                            break
            except OSError as exc:  # pragma: no cover
                logger.warning("按多级路径查 .strm 失败 path=%s err=%s", safe_reason(raw_path), safe_reason(exc))
            if len(hits) == 1:
                return hits[0], None
            if len(hits) > 1:
                return None, safe_reason(f"路径后缀 {target_suffix} 命中多条 .strm（>{len(hits) - 1}），触发歧义保护已安全跳过")
            return None, None

    # 3) 仅当事件完全无父目录信息时才按裸名兜底，且命中 >1 条强制跳过
    if name and "/" not in name and "\\" not in name:
        hits = []
        try:
            for p in root.rglob("*.strm"):
                if not p.is_symlink() and p.is_file() and p.name == name:
                    hits.append(p)
                    if len(hits) > 1:
                        return None, safe_reason(f"全库命中多条同名 .strm（{name}），存在跨作品歧义，已安全跳过")
        except OSError as exc:  # pragma: no cover
            logger.warning("按文件名查 .strm 失败 name=%s err=%s", safe_reason(name), safe_reason(exc))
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
            logger.debug("emby_webhook strm relative_to failed %s: %s", safe_reason(strm_path), safe_reason(exc))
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
    """Resolve the actual file only. Refuse legacy directory-only requests."""
    rel = "/".join(work_rel_parts)
    if not rel.lower().endswith(".strm"):
        return None, None, safe_reason("ambiguous_skip：目录坐标存在歧义，拒绝删除")
    cfg = load_effective_strm_config(db, create_if_missing=False)
    root = Path(cfg.get("strm_root_dir") or "/strm")
    anchor = read_strm_anchor(root / rel, strm_root=root, url_token=cfg.get("dl2_url_token"))
    target, reason = resolve_cloud_target(db, strm_rel_path=rel, anchor=anchor, strm_cfg=cfg)
    if target is None:
        return None, None, reason
    if detect_scope(target.full_path) != "episode":
        return None, None, safe_reason("unmapped")
    return target.full_path, target.account_name, None


def _resolve_event_file(db: Session, root: Path, path: Path) -> tuple[str | None, str | None, str | None]:
    try:
        parts = path.resolve().relative_to(root.resolve()).parts
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("STRM outside root: %s", safe_reason(exc))
        return None, None, safe_reason("outside_strm_root")
    return _resolve_drive_path_checked(db, parts)


def _resolve_drive_path(db: Session, work_rel_parts: tuple[str, ...]) -> tuple[str, str] | None:
    drive_path, account_name, _ambig = _resolve_drive_path_checked(db, work_rel_parts)
    if drive_path and account_name:
        return drive_path, account_name
    return None


def _debounced(key: str, window: int) -> bool:
    return not try_acquire_delete_debounce(key, window)


def _check_library_id_filter(cfg: dict[str, Any], payload: dict[str, Any]) -> bool:
    allowed = {str(x).strip() for x in (cfg.get("library_ids") or []) if str(x or "").strip()}
    if not allowed:
        return True
    item = (payload or {}).get("Item") or {}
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
    return bool(event_lib_ids & allowed)


_TEST_WEBHOOK_EVENTS = frozenset({
    "system.webhooktest",
    "system.notificationtest",
    "webhook.test",
    "notification.test",
    "test",
})


def _is_test_webhook_event(event: str, payload: dict[str, Any]) -> bool:
    ev = str(event or "").strip().lower()
    if ev in _TEST_WEBHOOK_EVENTS or ev.endswith(".webhooktest") or ev.endswith(".notificationtest"):
        return True
    if not ev:
        title = str((payload or {}).get("Title") or (payload or {}).get("Description") or "").lower()
        if "test" in title or "测试" in title:
            return True
    return False


def _extract_emby_server_name(payload: dict[str, Any]) -> str:
    srv = (payload or {}).get("Server")
    if isinstance(srv, dict):
        name = str(srv.get("Name") or "").strip()
        if name:
            return safe_reason(name, 80)
    return ""


def _record_non_delete_probe(event: str, payload: dict[str, Any], *, disabled: bool = False) -> dict[str, Any]:
    ev_label = event or "system.webhooktest"
    srv_name = _extract_emby_server_name(payload)
    srv_suffix = f"（来源：{srv_name}）" if srv_name else ""
    if disabled:
        detail = f"已收到 Emby 回调（事件：{ev_label}）{srv_suffix}，但「启用监听」开关未打开，请勾选右上角「启用监听」并保存。"
        _record_last_event(event=ev_label, action="ignored_disabled", detail=detail)
        return {"ok": True, "action": "ignored", "reason": "功能未启用（设置页 → Emby webhook）"}
    if _is_test_webhook_event(event, payload):
        detail = f"已收到 Emby 测试通知{srv_suffix}，回调地址与安全 Token 验证通过，删剧监听已就绪！"
        _record_last_event(event=ev_label, action="test_ok", detail=detail)
        return {"ok": True, "action": "test_ok", "reason": detail}
    detail = f"已收到 Emby 事件「{event or '空'}」{srv_suffix}（非删除事件，已忽略；回调链路连通正常）"
    _record_last_event(event=event or "(空)", action="ignored", detail=detail)
    return {"ok": True, "action": "ignored", "reason": safe_reason(f"非删除事件：{event or '(空)'}")}


def handle_emby_event_scoped(payload: dict[str, Any], *, token: str) -> dict[str, Any]:
    """零长持 get_db 异步入口（供 /api/inbound/emby/{token} 调用）：读配置后立刻释放连接。"""
    from app.db.session import session_scope

    with session_scope() as db:
        cfg = get_emby_webhook_config(db)
        cfg_strm = load_effective_strm_config(db)
    expected = str(cfg.get("token") or "")
    token_ok = bool(expected) and hmac.compare_digest(str(token or ""), expected)
    event = str((payload or {}).get("Event") or (payload or {}).get("event") or "").strip().lower()
    if not cfg["enabled"]:
        if token_ok:
            return _record_non_delete_probe(event, payload or {}, disabled=True)
        return {"ok": True, "action": "ignored", "reason": "功能未启用（设置页 → Emby webhook）"}
    if not token_ok:
        return {"ok": False, "action": "rejected", "reason": "token 不匹配"}
    if event == "deep.delete":
        if not _check_library_id_filter(cfg, payload or {}):
            return {"ok": True, "action": "ignored", "reason": "事件不属于允许的 library_ids 白名单，已跳过"}
        root = Path(str(cfg.get("strm_root_override") or cfg_strm.get("strm_root_dir") or "/strm"))
        strm_mode = str(cfg_strm.get("strm_mode") or "independent")
        url_token = str(cfg_strm.get("dl2_url_token") or "") or None
        return handle_deep_delete_event(None, payload or {}, cfg=cfg, strm_root=root, strm_mode=strm_mode, url_token=url_token)
    with session_scope() as db:
        return handle_emby_event(db, payload or {}, token=token)


def handle_emby_event(db: Session | None = None, payload: dict[str, Any] | None = None, *, token: str = "") -> dict[str, Any]:
    """处理一条 Emby webhook 事件（兼容既有单测同步签名，同时支持 StrmAssistant `deep.delete`）。"""
    if db is None:
        return handle_emby_event_scoped(payload or {}, token=token)
    payload = payload or {}
    cfg = get_emby_webhook_config(db)
    expected = str(cfg.get("token") or "")
    token_ok = bool(expected) and hmac.compare_digest(str(token or ""), expected)
    event = str(payload.get("Event") or payload.get("event") or "").strip().lower()
    if not cfg["enabled"]:
        if token_ok:
            return _record_non_delete_probe(event, payload, disabled=True)
        return {"ok": True, "action": "ignored", "reason": "功能未启用（设置页 → Emby webhook）"}
    if not token_ok:
        return {"ok": False, "action": "rejected", "reason": "token 不匹配"}

    if event not in {"library.deleted", "item.deleted", "deep.delete"}:
        return _record_non_delete_probe(event, payload, disabled=False)
    if not _check_library_id_filter(cfg, payload):
        return {"ok": True, "action": "ignored", "reason": "事件不属于允许的 library_ids 白名单，已跳过"}

    cfg_strm = load_effective_strm_config(db)
    root = Path(str(cfg.get("strm_root_override") or cfg_strm.get("strm_root_dir") or "/strm"))
    if event == "deep.delete":
        return handle_deep_delete_event(
            db, payload, cfg=cfg, strm_root=root,
            strm_mode=str(cfg_strm.get("strm_mode") or "independent"),
            url_token=str(cfg_strm.get("dl2_url_token") or "") or None,
        )

    item = payload.get("Item") or {}
    raw_path = str(item.get("Path") or payload.get("Path") or "").strip()
    name = str(item.get("FileName") or (raw_path.rsplit("/", 1)[-1] if raw_path else "") or "").strip()
    strm_path, strm_ambig_reason = _find_strm_for_event(
        root, raw_path=raw_path, name=name,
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
                logger.debug("emby_webhook cleanup missing strm records failed: %s", safe_reason(exc))
        reason = safe_reason(f"本地已无 {name or '(缺少文件名)'} 对应 .strm（安全跳过网盘删除；清理失效索引 {cleaned_scrape} / 台账 {cleaned_records}）")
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
    drive_path = account_name = resolution = None
    if mode != "clean_cache_only":
        drive_path, account_name, resolution = _resolve_event_file(db, root, strm_path)
        if resolution == CoordState.CONFIRMED_NOT_FOUND:
            mode = "clean_cache_only"
        elif not drive_path or not account_name:
            reason = safe_reason(resolution or "unmapped")
            _record_last_event(event=event, action="skipped", detail=reason)
            return {"ok": True, "action": "skipped", "mode": mode, "reason": reason}

    # 模式 1（安全推荐）：clean_cache_only — 仅清理本地 .strm/刮削索引/历史整理台账，不动网盘原文件
    if mode == "clean_cache_only":
        if _debounced(f"cache:{strm_path}", int(cfg.get("debounce_seconds") or 0)):
            return {"ok": True, "action": "debounced", "reason": safe_reason(f"{work_dir.name} 在去抖窗口内已处理过")}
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
                logger.debug("emby_webhook remove local strm failed: %s", safe_reason(exc))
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
            "action": "cleaned_local", "reason": resolution,
            "mode": mode,
            "dry_run": dry_run,
            "removed_strm": removed_strm,
            "cleaned_scrape": cleaned_scrape,
            "cleaned_records": cleaned_records,
            "message": msg,
        }

    if _debounced(f"file:{account_name}:{drive_path}", int(cfg.get("debounce_seconds") or 0)):
        return {"ok": True, "action": "debounced", "reason": safe_reason(f"{drive_path} 在去抖窗口内已处理过"), "work_path": drive_path}

    try:
        result = delete_work(
            db,
            work_path=drive_path,
            account_name=account_name,
            dry_run=dry_run,
            permanent=False,  # 硬性红线：webhook 永不做物理删除
            refresh_emby=True,
            deleted_by="emby_webhook",
            trigger="emby_webhook",
        )
    except Exception as exc:
        logger.warning("Emby webhook 删除失败 work=%s err=%s", safe_reason(drive_path), safe_reason(exc))
        operation_logs.write_operation_log(
            db,
            module="emby_webhook",
            action="library.deleted",
            status="failed",
            trigger="emby_webhook",
            target_type="drive_path",
            target_id=safe_reason(drive_path),
            target_name=safe_reason(work_dir.name),
            summary=safe_reason(f"Emby 删除联动失败：{work_dir.name}"),
            detail={"account": safe_reason(account_name), "error": safe_reason(exc)},
            error_message=safe_reason(exc, 1000),
        )
        db.commit()
        _record_last_event(event=event, action="failed", detail=safe_reason(exc, 200), work_path=drive_path)
        return {"ok": False, "action": "failed", "reason": safe_reason(exc, 300), "work_path": drive_path}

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
    "handle_emby_event_scoped",
    "masked_config",
]
