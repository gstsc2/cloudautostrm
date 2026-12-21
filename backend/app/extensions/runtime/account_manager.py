from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.adapters.adapter_factory import AccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.drive_account_roles import get_account_role
from app.services.account_selector import extract_free_ratio_from_profile_json


class DatabaseAccountManager:
    def __init__(self, db: Session, *, no_login: bool = False):
        self.manager = AccountManager()
        rows = (
            db.execute(
                select(DriveAccount).order_by(
                    DriveAccount.priority.asc(),
                    DriveAccount.is_default.desc(),
                    DriveAccount.id.asc(),
                )
            )
            .scalars()
            .all()
        )
        self.account_generations = {row.name: (row.id, row.credential_epoch) for row in rows}
        payload = {
            'accounts': [
                {
                    'id': int(item.id),
                    'credential_epoch': item.credential_epoch,
                    'name': item.name,
                    'account_role': get_account_role(item),
                    'drive_type': item.drive_type,
                    'priority': int(getattr(item, 'priority', 100) or 100),
                    'runtime_status': str(getattr(item, 'runtime_status', '') or '').strip().lower(),
                    'free_ratio': extract_free_ratio_from_profile_json(getattr(item, 'profile_json', None)),
                    'config': AdapterRegistry.parse_config_json(item.drive_type, item.config_json, item.cookie),
                    'cookie': AdapterRegistry.serialize_config(
                        item.drive_type,
                        AdapterRegistry.parse_config_json(item.drive_type, item.config_json, item.cookie),
                    ),
                    'enabled': item.enabled,
                    'default': item.is_default,
                }
                for item in rows
            ]
        }
        self.db = None
        self.accounts = []
        self.manager.load_accounts(payload, no_login=no_login)

    def get_adapter_for_task(
        self,
        task: dict,
        *,
        allow_inactive: bool = False,
        exclude: set[str] | None = None,
    ):
        return self.manager.get_adapter_for_task(task, allow_inactive=allow_inactive, exclude=exclude)

    def get_adapter(self, name: str):
        return self.manager.get_adapter(name)

    def get_default_adapter(self):
        return self.manager.get_default_adapter()

    def init_for_tasks(self, tasks: list[dict]) -> None:
        self.manager.init_adapters_for_tasks(tasks)

    def get_last_init_error(self, task: dict) -> str | None:
        fn = getattr(self.manager, "get_last_init_error", None)
        return fn(task) if callable(fn) else None
