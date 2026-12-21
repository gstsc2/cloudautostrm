"""Wake optional listeners after configuration commits, including config imports."""

import logging
from threading import RLock

from sqlalchemy import event, inspect
from sqlalchemy.orm import object_session

from app.db import session
from app.extensions.runtime.telegram_bot_manager import telegram_bot_manager
from app.models.drive_account import DriveAccount
from app.models.notification_setting import NotificationSetting
from app.models.system_config import SystemConfig
from app.services import life_115_daemon, telegram_user_monitor
from app.services.telegram_bot.config import load_telegram_bot_config

logger = logging.getLogger(__name__)
_lock = RLock()
_active = False


def _bot():
    with session.SessionLocal() as db:
        enabled = load_telegram_bot_config(db).enabled
    if enabled:
        telegram_bot_manager.start()
    else:
        telegram_bot_manager.shutdown()


def _user():
    manager = telegram_user_monitor.telegram_user_monitor_manager
    with session.SessionLocal() as db:
        cfg = telegram_user_monitor._load_raw_user_monitor_config(db)
    if (cfg.get("enabled") and str(cfg.get("api_id") or "").isdigit() and cfg.get("api_hash")
            and cfg.get("session_string") and any(c.get("enabled", True) for c in cfg["monitored_chats"])
            and telegram_user_monitor.is_telethon_available()):
        manager.start()
    else:
        manager.shutdown()


def reconcile(fn):
    with _lock:
        if _active:
            fn()


def _changed(mapper, connection, row):
    if not _active:
        return
    db = object_session(row)
    if db is None:
        return
    if isinstance(row, DriveAccount):
        state = inspect(row)
        if row.drive_type != "115" and not state.attrs.drive_type.history.has_changes():
            return
        if row in db.dirty and not any(state.attrs[key].history.has_changes() for key in (
            "enabled", "drive_type", "_config_json_stored", "_cookie_stored",
        )):
            return
        fn = life_115_daemon.ensure_running
    elif isinstance(row, NotificationSetting):
        fn = _bot
    elif row.config_key == telegram_user_monitor.USER_MONITOR_CONFIG_KEY:
        fn = _user
    else:
        return
    def committed():
        reconcile(fn)
        if fn is _bot:
            telegram_bot_manager.reload()
        elif fn is _user:
            telegram_user_monitor.telegram_user_monitor_manager.reload()

    session.after_session_commit(db, committed)


def set_active(active):
    global _active
    with _lock:
        _active = active


def start_bot():
    reconcile(_bot)


def start_user():
    reconcile(_user)


def start_life():
    reconcile(life_115_daemon.ensure_running)


def refresh():
    # Low-frequency fallback for out-of-process edits and failed startup reads.
    for start in (start_bot, start_user, start_life):
        try:
            start()
        except Exception as exc:
            logger.warning("监听配置刷新失败 %s: %s", start.__name__, type(exc).__name__)


for _model in (DriveAccount, NotificationSetting, SystemConfig):
    for _action in ("after_insert", "after_update", "after_delete"):
        event.listen(_model, _action, _changed)
