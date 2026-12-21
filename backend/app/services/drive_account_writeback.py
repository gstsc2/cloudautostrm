"""Apply runtime data only to the credential generation that produced it."""
from dataclasses import dataclass
from datetime import datetime
import json

from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.extensions.runtime.adapter_credential_store import credential_callback_generation
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.routing_v2.lifecycle import track_account_changes
from app.services.token_refresh_guard import ROTATED_CREDENTIAL_KEYS, extract_token_fingerprint_map, lock_credential_account


@dataclass(slots=True)
class DriveAccountSnapshot:
    id: int
    name: str
    drive_type: str
    config_json: str | None
    cookie: str | None
    enabled: bool
    runtime_status: str | None
    probe_fail_count: int
    updated_at: datetime | None = None
    last_checked_at: datetime | None = None
    credential_epoch: int | None = None


@dataclass(slots=True)
class DriveAccountProbeOutcome:
    runtime_status: str
    last_error: str | None
    config_json: str | None
    cookie: str | None
    profile_json: str | None
    probe_fail_count: int
    enabled: bool
    last_checked_at: datetime
    reason_code: str = ""


def current_account(db, snapshot):
    row = lock_credential_account(db, snapshot.id)
    if not row or row.drive_type != snapshot.drive_type or row.enabled != snapshot.enabled:
        return None
    # Phase 4-3 (A-04): Fence writebacks by `credential_epoch` + lifecycle state, NOT `updated_at`
    # or `cookie`/`config_json`, so concurrent non-credential edits (e.g. `priority`) or already-
    # persisted token rotations never cause a probe/sign-in to discard rotated tokens.
    if snapshot.credential_epoch is not None:
        if int(row.credential_epoch or 0) != int(snapshot.credential_epoch):
            return None
        return row
    if any(getattr(row, key) != getattr(snapshot, key) for key in ("enabled", "name")):
        return None
    return row


def merge_refresh(db, row, exported):
    # Only provider-rotated credentials may change. Never project adapter defaults or routing keys.
    cfg = AdapterRegistry.parse_config_json(row.drive_type, row.config_json, row.cookie)
    changes = {k: v for k, v in (exported or {}).items() if k in ROTATED_CREDENTIAL_KEYS and v and v != cfg.get(k)}
    if changes:
        track_account_changes(db)
        cfg.update(changes)
        row.config_json = json.dumps(cfg, ensure_ascii=False)
        row.cookie = AdapterRegistry.serialize_config(row.drive_type, cfg)
    return changes


def _drive_secret_keys(drive_type: str) -> set[str]:
    meta = AdapterRegistry.get_drive_type_meta(drive_type)
    keys = {
        str(field.get("key") or "")
        for field in (meta.get("config_fields") or [])
        if field.get("secret") and field.get("key")
    }
    keys.update(
        {
            "cookie", "ssoncookie", "cookiejar", "SSON", "COOKIE_LOGIN_USER", "OPENINFO",
            "refresh_token", "refreshToken", "access_token", "accessToken", "query_token", "device_id",
            "password", "passWord", "proxy_url", "authorization", "client_secret", "token",
        }
    )
    return keys


def _credentials_changed(drive_type: str, before: dict, after: dict) -> bool:
    # Compare normalized login fields after masked values have been restored.
    keys = _drive_secret_keys(drive_type) - {"proxy_url", "recycle_password"}
    keys.update({"username", "phone_number", "open_client_id", "open_client_secret", "loginUuid",
                 "open_access_token", "open_refresh_token", "tv_access_token", "tv_refresh_token", "cookies", "base_url"})
    return any(before.get(key) != after.get(key) for key in keys)


class AuthCompletion:
    """Fence independent saver callbacks and the final account update against the same login."""

    def __init__(self, account: DriveAccount | DriveAccountSnapshot):
        self.id, self.name, self.drive_type = account.id, account.name, account.drive_type
        self.credential_epoch = account.credential_epoch
        self.credentials_before_auth = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        # The saver advances only this copy. The original login and epoch stay fixed.
        self.expected = dict(self.credentials_before_auth)

    def callbacks(self):
        return credential_callback_generation(self, expected_credentials=self.expected)

    def matches(self, account: DriveAccount) -> bool:
        if account.credential_epoch != self.credential_epoch or account.drive_type != self.drive_type:
            return False
        current = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        return extract_token_fingerprint_map(current) == extract_token_fingerprint_map(self.expected)

    def lock(self, db: Session) -> DriveAccount:
        account = lock_credential_account(db, self.id)
        if account is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
        if not self.matches(account):
            raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "账号凭证已变更，请重新发起验证")
        return account
