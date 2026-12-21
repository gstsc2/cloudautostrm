"""Single-writer credential-family coordination and unknown-outcome hard-stop guard (Phase 4-3).

Design invariants (0 DDL, persisted via per-account & per-token rows in `system_configs` + `drive_account_token_locks`):
- Credential-family leader: accounts of the same `drive_type` sharing the same refresh credential
  serialize on a single deterministic DB lock row (`min(account_id)`).
- Per-account atomic guard rows (`token_refresh_guard:{account_id}`): eliminates cross-drive shared-blob
  lost-update races and cold-start UNIQUE constraint collisions.
- Per-token tombstones (`token_refresh_tombstone:{token_hash}`): persists independently of individual
  account rows so sibling accounts holding an unconfirmed or already-consumed refresh token remain
  hard-stopped even after the primary account re-authorizes or is deleted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.system_config import SystemConfig

logger = logging.getLogger(__name__)

UNKNOWN_OUTCOME_CONFIG_KEY = "token_refresh_unknown_states"
GUARD_KEY_PREFIX = "token_refresh_guard:"
TOMBSTONE_KEY_PREFIX = "token_refresh_tombstone:"

_GUARD_WRITE_LOCK = threading.Lock()

# Provider-rotated credential keys allowed to be merged back by background adapter writeback.
# Non-credential admin fields (priority, proxy_url, account_role, default_transfer_dir, etc.)
# are intentionally excluded so in-flight stale adapters can never overwrite admin edits.
ROTATED_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "access_token",
        "refresh_token",
        "accessToken",
        "refreshToken",
        "cookie",
        "cookies",
        "token",
        "authorization",
        "Authorization",
        "expires_at",
        "expires_in",
        "expire_time",
        "token_expire_time",
        "access_token_expire",
        "login_time",
        "open_access_token",
        "open_refresh_token",
        "open_token_expires_at",
        "ssoncookie",
        "SSON",
        "cookiejar",
        "device_id",
        "tv_access_token",
        "tv_refresh_token",
        "query_token",
        "sessionKey",
        "sessionSecret",
        "session_key",
        "session_secret",
        "captcha_token",
        "credit_key",
        "uid",
        "cid",
        "seid",
        "kid",
        "UID",
        "CID",
        "SEID",
        "KID",
        "user_id",
        "user_name",
        "nick_name",
        "client_id",
        "web_cookie",
        "app_cookie",
    }
)

_FAMILY_TOKEN_KEYS: tuple[str, ...] = (
    "refresh_token",
    "refreshToken",
    "open_refresh_token",
    "tv_refresh_token",
    "ssoncookie",
    "SSON",
    "authorization",
    "Authorization",
    "token",
    "cookie",
)

_SINGLE_USE_REFRESH_KEYS: tuple[str, ...] = (
    "refresh_token",
    "refreshToken",
    "open_refresh_token",
    "tv_refresh_token",
)


def _guard_key(account_id: int) -> str:
    return f"{GUARD_KEY_PREFIX}{int(account_id)}"


def _tombstone_key(token_hash: str) -> str:
    return f"{TOMBSTONE_KEY_PREFIX}{str(token_hash).strip()[:32]}"


def hash_token_digest(raw_token: str | None) -> str:
    cleaned = str(raw_token or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]


def extract_primary_refresh_token(cfg: dict[str, Any] | None) -> str:
    if not isinstance(cfg, dict):
        return ""
    for key in _SINGLE_USE_REFRESH_KEYS:
        val = str(cfg.get(key) or "").strip()
        if val:
            return val
    return ""


def extract_token_fingerprint_map(cfg: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(cfg, dict):
        return out
    for key in (*_FAMILY_TOKEN_KEYS, "access_token", "accessToken", "open_access_token",
                "tv_access_token", "cookies", "web_cookie", "app_cookie", "cookiejar"):
        val = str(cfg.get(key) or "").strip()
        if val:
            out[key] = hash_token_digest(val)
    return out


def compute_credential_family_key(drive_type: str, cfg: dict[str, Any] | None) -> str | None:
    """Compute a deterministic credential-family fingerprint for accounts sharing one upstream token."""
    dt = str(drive_type or "").strip().lower()
    if not dt or not isinstance(cfg, dict):
        return None
    for key in _FAMILY_TOKEN_KEYS:
        val = str(cfg.get(key) or "").strip()
        if val:
            digest = hashlib.sha256(f"{dt}:{key}:{val}".encode("utf-8")).hexdigest()[:32]
            return f"{dt}:{digest}"
    return None


def resolve_credential_family_members(
    db: Session,
    account: DriveAccount,
) -> tuple[int, list[DriveAccount], str | None]:
    """Return `(leader_account_id, family_members, family_key)` for `account`."""
    dt = str(account.drive_type or "").strip()
    cfg = AdapterRegistry.parse_config_json(dt, account.config_json, account.cookie)
    family_key = compute_credential_family_key(dt, cfg)
    if not family_key:
        return int(account.id), [account], None

    peers = db.execute(
        select(DriveAccount).where(DriveAccount.drive_type == dt).order_by(DriveAccount.id.asc())
    ).scalars().all()
    members: list[DriveAccount] = []
    for peer in peers:
        if int(peer.id) == int(account.id):
            members.append(peer)
            continue
        peer_cfg = AdapterRegistry.parse_config_json(dt, peer.config_json, peer.cookie)
        if compute_credential_family_key(dt, peer_cfg) == family_key:
            members.append(peer)
    if not members:
        members = [account]
    leader_id = min(int(m.id) for m in members)
    return leader_id, members, family_key


def _read_json_config_row(db: Session, config_key: str) -> dict[str, Any] | None:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == config_key).limit(1)
    ).scalars().first()
    if row is None or not str(row.config_json or "").strip():
        return None
    try:
        parsed = json.loads(row.config_json)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError) as exc:
        logger.debug("[token_refresh_guard] invalid json ignored key=%s: %s", config_key, exc)
        return None


def _upsert_json_config_row(db: Session, config_key: str, payload: dict[str, Any]) -> None:
    """Atomic per-key upsert using SAVEPOINT retry on concurrent cold-start insert collision."""
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _GUARD_WRITE_LOCK:
        row = db.execute(
            select(SystemConfig).where(SystemConfig.config_key == config_key).limit(1)
        ).scalars().first()
        if row is not None:
            row.config_json = serialized
            db.flush()
            return
        try:
            with db.begin_nested():
                db.add(SystemConfig(config_key=config_key, config_json=serialized))
                db.flush()
        except IntegrityError:
            row = db.execute(
                select(SystemConfig).where(SystemConfig.config_key == config_key).limit(1)
            ).scalars().first()
            if row is not None:
                row.config_json = serialized
                db.flush()
            else:
                raise


def _load_legacy_states_map(db: Session) -> dict[str, dict[str, Any]]:
    data = _read_json_config_row(db, UNKNOWN_OUTCOME_CONFIG_KEY)
    return data if isinstance(data, dict) else {}


def get_refresh_outcome_state(db: Session, account_id: int) -> dict[str, Any] | None:
    entry = _read_json_config_row(db, _guard_key(account_id))
    if isinstance(entry, dict):
        return dict(entry)
    legacy = _load_legacy_states_map(db)
    leg_entry = legacy.get(str(int(account_id)))
    return dict(leg_entry) if isinstance(leg_entry, dict) else None


def get_token_tombstone(db: Session, token_hash: str) -> dict[str, Any] | None:
    th = str(token_hash or "").strip()
    if not th:
        return None
    return _read_json_config_row(db, _tombstone_key(th))


def record_consumed_refresh_token(
    db: Session,
    *,
    drive_type: str,
    old_refresh_token: str,
    reason: str = "该单次刷新令牌已在正常旋转中消费作废，禁止老备份或旧进程再次重放",
) -> None:
    """Record a rotated-out single-use refresh token digest so older backups/siblings cannot replay it."""
    token_hash = hash_token_digest(old_refresh_token)
    if not token_hash:
        return
    existing = get_token_tombstone(db, token_hash)
    if isinstance(existing, dict) and existing.get("state") == "unknown_outcome":
        # Never downgrade unknown_outcome tombstone to consumed
        return
    _upsert_json_config_row(
        db,
        _tombstone_key(token_hash),
        {
            "state": "consumed",
            "drive_type": str(drive_type or "").strip(),
            "token_hash": token_hash,
            "reason": scrub_sensitive_text(reason, max_len=240),
            "updated_at": round(time.time(), 3),
        },
    )


def lock_credential_account(db: Session, account_id: int) -> DriveAccount | None:
    """Lock the policy before any account CAS, including independent saver transactions."""
    from app.services.routing_v2.policy_store import latest

    with db.no_autoflush:
        latest(db, lock=True)
    return db.get(DriveAccount, int(account_id), populate_existing=True, with_for_update=True)


def _current_generation(db, account_id, credential_epoch, token_hash):
    account = lock_credential_account(db, account_id)
    if account is None or int(account.credential_epoch or 0) != int(credential_epoch or 0):
        return None
    if token_hash:
        cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        current = extract_primary_refresh_token(cfg)
        if current and hash_token_digest(current) != token_hash:
            return None
    return account


def mark_refresh_in_flight(
    db: Session,
    *,
    account_id: int,
    drive_type: str,
    old_refresh_token: str,
    fence: str,
    credential_epoch: int,
) -> bool:
    token_hash = hash_token_digest(old_refresh_token)
    if not token_hash or _current_generation(db, account_id, credential_epoch, token_hash) is None:
        return False
    _upsert_json_config_row(
        db,
        _guard_key(account_id),
        {
            "state": "in_flight",
            "account_id": int(account_id),
            "drive_type": str(drive_type or "").strip(),
            "token_hash": token_hash,
            "fence": str(fence or ""),
            "credential_epoch": int(credential_epoch or 0),
            "updated_at": round(time.time(), 3),
        },
    )
    return True


def mark_refresh_unknown_outcome(
    db: Session,
    *,
    account_id: int,
    drive_type: str,
    old_refresh_token: str,
    fence: str,
    credential_epoch: int,
    reason: str = "",
) -> None:
    token_hash = hash_token_digest(old_refresh_token)
    safe_reason = scrub_sensitive_text(
        reason or "单次刷新令牌已发出但未收到确认回执，已停止自动重放，请重新授权该账号",
        max_len=240,
    )
    now_ts = round(time.time(), 3)
    entry = {
        "state": "unknown_outcome",
        "account_id": int(account_id),
        "drive_type": str(drive_type or "").strip(),
        "token_hash": token_hash,
        "fence": str(fence or ""),
        "credential_epoch": int(credential_epoch or 0),
        "reason": safe_reason,
        "updated_at": now_ts,
    }
    acc = _current_generation(db, account_id, credential_epoch, token_hash)
    if acc is None:
        # A late failure only concerns the dispatched token. Keep an existing
        # consumed tombstone and the replacement generation's guard intact.
        if not token_hash or get_token_tombstone(db, token_hash):
            return
    else:
        _upsert_json_config_row(db, _guard_key(account_id), entry)
    if token_hash:
        _upsert_json_config_row(
            db,
            _tombstone_key(token_hash),
            {
                "state": "unknown_outcome",
                "drive_type": str(drive_type or "").strip(),
                "token_hash": token_hash,
                "reason": safe_reason,
                "updated_at": now_ts,
            },
        )
    if acc is not None:
        acc.runtime_status = "reauth_required"
        acc.last_error = safe_reason
        db.flush()


def clear_refresh_outcome_state(db: Session, account_ids: list[int] | set[int]) -> bool:
    """Clear per-account guard rows ONLY; token tombstones remain intact to protect sibling accounts holding old tokens."""
    ids = [int(aid) for aid in account_ids]
    if not ids:
        return False
    removed = False
    with _GUARD_WRITE_LOCK:
        target_keys = [_guard_key(aid) for aid in ids]
        res = db.execute(delete(SystemConfig).where(SystemConfig.config_key.in_(target_keys)))
        if int(getattr(res, "rowcount", 0) or 0) > 0:
            removed = True
        # Clean legacy shared blob entry if present (without deleting tombstones)
        legacy = _load_legacy_states_map(db)
        if legacy:
            leg_changed = False
            for aid in ids:
                if str(aid) in legacy:
                    legacy.pop(str(aid), None)
                    leg_changed = True
                    removed = True
            if leg_changed:
                row = db.execute(
                    select(SystemConfig).where(SystemConfig.config_key == UNKNOWN_OUTCOME_CONFIG_KEY).limit(1)
                ).scalars().first()
                if row is not None:
                    row.config_json = json.dumps(legacy, ensure_ascii=False, separators=(",", ":"))
        db.flush()
    return removed


def reset_replaced_credentials(db: Session, account: DriveAccount, before: dict, after: dict) -> None:
    """Only a manual replacement can retire a stale login requirement. Never enable here."""
    old_token = extract_primary_refresh_token(before)
    new_token = extract_primary_refresh_token(after)
    if old_token and old_token == new_token:
        # An access-only change cannot resolve the outstanding single-use refresh.
        return
    keys = (*_FAMILY_TOKEN_KEYS, "access_token", "accessToken", "open_access_token", "tv_access_token", "cookies")
    if not any(after.get(key) and after.get(key) != before.get(key) for key in keys):
        return
    clear_refresh_outcome_state(db, [int(account.id)])
    if (account.runtime_status == "reauth_required"
            and not is_account_in_unknown_outcome(db, int(account.id), current_cfg=after)[0]):
        # Leave the new generation unverified until its own probe succeeds.
        account.runtime_status = "inactive"
        account.last_error = None


def should_preserve_reauth_on_probe(account: DriveAccount, db: Session | None) -> tuple[bool, str]:
    """Return `(preserve_reauth, reason)` so probe never overwrites `reauth_required` back to `error`/`active`."""
    if str(account.runtime_status or "").strip().lower() == "reauth_required":
        return True, str(account.last_error or "").strip()
    if db is None or getattr(account, "id", None) is None:
        return False, ""
    try:
        cur_cfg = AdapterRegistry.parse_config_json(str(account.drive_type or ""), account.config_json, account.cookie)
        return is_account_in_unknown_outcome(db, int(account.id), current_cfg=cur_cfg)
    except Exception as exc:
        logger.debug("should_preserve_reauth_on_probe skipped id=%s: %s", account.id, exc)
        return False, ""


def is_account_in_unknown_outcome(
    db: Session,
    account_id: int,
    *,
    current_cfg: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Check if `account_id` (or its current refresh token digest) is currently hard-stopped by `unknown_outcome`."""
    cur_hash = hash_token_digest(extract_primary_refresh_token(current_cfg)) if current_cfg is not None else ""
    entry = get_refresh_outcome_state(db, account_id)
    if isinstance(entry, dict) and str(entry.get("state") or "") == "unknown_outcome":
        rec_hash = str(entry.get("token_hash") or "")
        if not cur_hash or not rec_hash or rec_hash == cur_hash:
            return True, str(entry.get("reason") or "单次刷新令牌上次刷新结果未知，已设为待重新授权")
    if cur_hash:
        tomb = get_token_tombstone(db, cur_hash)
        if isinstance(tomb, dict) and str(tomb.get("state") or "") in {"unknown_outcome", "consumed"}:
            return True, str(tomb.get("reason") or "该刷新令牌已消费或结果未知，已停止自动重放，请重新授权")
    return False, ""


def is_refresh_blocked_by_unknown_outcome(
    db: Session,
    *,
    account_id: int,
    credential_epoch: int,
    current_cfg: dict[str, Any] | None,
    current_fence: str = "",
    family_member_ids: list[int] | None = None,
) -> tuple[bool, str]:
    """Return `(blocked, reason)` if this account/family/token digest has an unresolved or consumed refresh attempt."""
    cur_token = extract_primary_refresh_token(current_cfg)
    cur_hash = hash_token_digest(cur_token)
    if not cur_hash:
        return False, ""

    # 1. Check token-level tombstone FIRST (survives sibling re-auth or primary deletion!)
    tomb = get_token_tombstone(db, cur_hash)
    if isinstance(tomb, dict) and str(tomb.get("state") or "") in {"unknown_outcome", "consumed"}:
        reason = str(
            tomb.get("reason")
            or "同凭据族单次刷新令牌结果未知或已消费，已禁止自动重放，请为当前账号重新授权"
        )
        acc = _current_generation(db, account_id, credential_epoch, cur_hash)
        if acc is not None and acc.runtime_status != "reauth_required":
            acc.runtime_status = "reauth_required"
            acc.last_error = reason
            db.flush()
        return True, reason

    # 2. Check per-account guard rows for account + credential-family siblings (plus legacy fallback)
    check_ids = list(family_member_ids or [account_id])
    if int(account_id) not in check_ids:
        check_ids.append(int(account_id))
    for aid in check_ids:
        entry = get_refresh_outcome_state(db, aid)
        if not isinstance(entry, dict):
            continue
        state = str(entry.get("state") or "")
        if state not in {"unknown_outcome", "in_flight"}:
            continue
        recorded_hash = str(entry.get("token_hash") or "")
        recorded_fence = str(entry.get("fence") or "")
        recorded_epoch = int(entry.get("credential_epoch") or 0)
        # Re-entry by the exact same fence is allowed; a different/successor fence is blocked!
        if current_fence and recorded_fence == current_fence and state == "in_flight":
            continue
        # If admin updated credentials (token changed), stale block on old token no longer applies.
        if recorded_hash and recorded_hash != cur_hash:
            continue
        if int(credential_epoch or 0) > recorded_epoch and recorded_hash != cur_hash:
            continue
        if state == "in_flight":
            # Promote stale crashed/unacknowledged in_flight record to unknown_outcome + tombstone
            reason = "上一次刷新请求结果未知（可能超时或进程中断），为防止重复消费单次刷新令牌已停止自动重试，请重新授权"
            mark_refresh_unknown_outcome(
                db,
                account_id=int(account_id),
                drive_type=str(entry.get("drive_type") or ""),
                old_refresh_token=cur_token,
                fence=recorded_fence,
                credential_epoch=credential_epoch,
                reason=reason,
            )
            return True, reason
        reason = str(
            entry.get("reason")
            or "单次刷新令牌上次刷新结果未知，已停止自动重放，请重新授权该账号"
        )
        acc = _current_generation(db, account_id, credential_epoch, cur_hash)
        if acc is not None and acc.runtime_status != "reauth_required":
            acc.runtime_status = "reauth_required"
            acc.last_error = reason
            db.flush()
        return True, reason
    return False, ""
