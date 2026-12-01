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

import hmac
import logging
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import operation_logs
from app.services.dl302_strm import load_effective_strm_config
from app.services.library_delete import delete_work
from app.services.system_settings import get_or_create_system_config

logger = logging.getLogger(__name__)

CONFIG_KEY = "emby_webhook"
DEFAULT_DEBOUNCE_SECONDS = 600
_DEBOUNCE_LOCK = threading.Lock()
_LAST_SEEN: dict[str, float] = {}


def _defaults() -> dict[str, Any]:
    return {
        "enabled": False,
        "token": "",
        "library_ids": [],
        "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS,
        "dry_run": True,
    }


def get_emby_webhook_config(db: Session) -> dict[str, Any]:
    item = get_or_create_system_config(db, config_key=CONFIG_KEY)
    raw = item.config_json or {}
    try:
        import json

        payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception:
        payload = {}
    cfg = _defaults()
    cfg.update({k: payload.get(k, cfg[k]) for k in cfg})
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["dry_run"] = bool(cfg.get("dry_run", True))
    cfg["token"] = str(cfg.get("token") or "")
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
    for key in ("enabled", "token", "library_ids", "debounce_seconds", "dry_run"):
        if key in (payload or {}):
            cfg[key] = payload[key]
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["dry_run"] = bool(cfg.get("dry_run"))
    cfg["token"] = str(cfg.get("token") or "").strip()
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
    return out


def _find_strm_for_name(root: Path, name: str) -> Path | None:
    if not name or "/" in name or "\\" in name:
        return None
    try:
        for p in root.rglob("*.strm"):
            if p.is_file() and p.name == name:
                return p
    except OSError as exc:  # pragma: no cover
        logger.warning("按文件名查 .strm 失败 name=%s err=%s", name, exc)
    return None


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


def _resolve_drive_path(db: Session, work_rel_parts: tuple[str, ...]) -> tuple[str, str] | None:
    """用 lsdir 缓存把「分类/子类/作品」翻译成网盘绝对路径 + 账号名（防 SQL LIKE 通配符误匹配）。"""
    if not work_rel_parts:
        return None
    suffix = "/" + "/".join(work_rel_parts)
    escaped_suffix = _escape_like(suffix)
    rows = db.execute(
        select(DriveAccountLsdirCache)
        .where(
            DriveAccountLsdirCache.is_dir.is_(True),
            DriveAccountLsdirCache.full_path.like("%" + escaped_suffix, escape="\\"),
        )
        .limit(10)
    ).scalars().all()
    row = next((r for r in rows if str(r.full_path or "").endswith(suffix)), None)
    if row is None:
        return None
    account = db.execute(select(DriveAccount).where(DriveAccount.id == int(row.account_id))).scalars().first()
    if account is None:
        return None
    return str(row.full_path), str(account.name)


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
    root = Path(str(cfg_strm.get("strm_root_dir") or "/strm"))

    strm_path = _find_strm_for_name(root, name) if name else None
    if strm_path is None:
        # 文件已不在 → 这是我们自己 prune 掉 .strm 后 Emby 的跟进事件，绝不能删网盘
        return {
            "ok": True,
            "action": "skipped",
            "reason": f"本地已无 {name or '(缺少文件名)'} 对应的 .strm（判定为自身清库引起），跳过",
        }

    work_dir = _work_dir_of(root, strm_path)
    try:
        work_rel_parts = work_dir.relative_to(root).parts
    except ValueError:
        work_rel_parts = ()
    if len(work_rel_parts) < 2:
        return {"ok": True, "action": "skipped", "reason": f"作品目录层级过浅，跳过：{work_dir}"}

    resolved = _resolve_drive_path(db, work_rel_parts)
    if resolved is None:
        return {
            "ok": True,
            "action": "skipped",
            "reason": f"缓存里找不到网盘路径（{'/'.join(work_rel_parts)}），请先刷新 lsdir 缓存",
        }
    drive_path, account_name = resolved

    if _debounced(drive_path, int(cfg.get("debounce_seconds") or 0)):
        return {"ok": True, "action": "debounced", "reason": f"{drive_path} 在去抖窗口内已处理过", "work_path": drive_path}

    try:
        result = delete_work(
            db,
            work_path=drive_path,
            account_name=account_name,
            dry_run=bool(cfg.get("dry_run", True)),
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
        return {"ok": False, "action": "failed", "reason": str(exc)[:300], "work_path": drive_path}

    return {
        "ok": True,
        "action": "deleted",
        "dry_run": bool(cfg.get("dry_run", True)),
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
