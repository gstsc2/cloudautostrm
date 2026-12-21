"""Activate the existing 115 worker only for accounts configured to use it."""

from sqlalchemy import select

from app.db import session
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.lsdir_engine.life_115_daemon import _parse_bool_flag, life_115_realtime_daemon

_delta_enabled = None


def ensure_running() -> None:
    """Reconcile committed configuration on startup and after account changes."""
    global _delta_enabled
    realtime = delta = False
    with session.SessionLocal() as reader:
        for account in reader.scalars(select(DriveAccount).where(
            DriveAccount.enabled.is_(True), DriveAccount.drive_type == "115",
        )):
            cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
            if _parse_bool_flag(cfg.get("life_realtime_enabled")):
                realtime = True
            elif _parse_bool_flag(cfg.get("life_delta_enabled")):
                delta = True
    _delta_enabled = delta
    if realtime:
        if not life_115_realtime_daemon.start():
            life_115_realtime_daemon.notify_config_changed()
    elif life_115_realtime_daemon.status()["running"]:
        life_115_realtime_daemon.stop()


def poll_delta_if_enabled():
    if _delta_enabled is False:
        return
    from app.services.lsdir_engine.delta_115 import poll_enabled_115_life_delta_accounts

    return poll_enabled_115_life_delta_accounts()
