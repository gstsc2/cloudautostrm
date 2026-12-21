"""运行意图只从本次请求解析。手选白名单的优先级高于一切搜源配置。"""
from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FixedLinkDramaRunner:
    selected: bool = False
    automatic = False

    def drives(self, task, task_drive, preferred, config):
        return {task_drive.lower()} if task_drive else set()

    def restore_quality(self, failed):
        return failed


class AutoSourceDramaRunner:
    selected = False
    automatic = True

    def drives(self, task, task_drive, preferred, config):
        if getattr(task, "account_name", None) and not preferred:
            return {task_drive.lower()} if task_drive else set()
        return set(preferred) or {
            str(d).strip().lower() for d in config.get("preferred_drives") or [] if str(d).strip()
        } or ({task_drive.lower()} if task_drive else set())

    def restore_quality(self, failed):
        # 失效的热链不能把旧清晰度、文件数和最大集号变成换源下限。
        return False


def pending_trial(extra):
    config = extra.get("auto_search")
    state = config.get("repair_state") if isinstance(config, dict) else None
    pending = state.get("pending_transfer") if isinstance(state, dict) else None
    return isinstance(pending, dict) and bool(pending.get("operation"))


def drama_runner(extra):
    if "selected_fids" in extra:
        return FixedLinkDramaRunner(selected=True)
    cfg = extra.get("auto_search")
    if extra.get("dynamic_search_each_run") or (
        isinstance(cfg, dict) and cfg.get("enabled") and not cfg.get("keep_manual")
    ):
        return AutoSourceDramaRunner()
    return FixedLinkDramaRunner()


def _pick_drive_type(db: Session, task: Any) -> str | None:
    account_name = str(getattr(task, "account_name", "") or "").strip()
    if account_name:
        row = db.execute(select(DriveAccount.drive_type).where(DriveAccount.name == account_name)).scalars().first()
        if row:
            dt = str(row or "").strip()
            return dt or None
    detected = AdapterRegistry.detect_drive_type(str(getattr(task, "shareurl", "") or ""))
    return str(detected or "").strip() or None


def _list_enabled_drive_types(db: Session) -> list[str]:
    """F-064 / F-073: 当未指定账号与 preferred_drives 时，按账号优先级收集所有可用网盘类型。"""
    rows = (
        db.execute(
            select(DriveAccount.drive_type)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    out: list[str] = []
    for raw in rows:
        dt = str(raw or "").strip().lower()
        if dt and dt not in out:
            out.append(dt)
    return out


def _pick_int(value: Any) -> int | None:
    try:
        number = int(value)
    except Exception as exc:
        logger.debug("parse positive int failed: %s", exc)
        return None
    return number if number > 0 else None


def _pick_datetime_value(value: str | None) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except Exception as exc:
            logger.debug("parse timestamp format %s failed: %s", fmt, exc)
            continue
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except Exception as exc:
        logger.debug("parse iso timestamp failed: %s", exc)
        return 0
