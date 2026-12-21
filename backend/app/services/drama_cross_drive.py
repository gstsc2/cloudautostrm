"""追剧备链的跨盘准入。选择和提交均按同一账号、凭据代次与保存根复核。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re

from sqlalchemy import select

from app.core.net_safety import is_masked_secret_placeholder
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.canonical_episode_slot import anchored
from app.services.drive_account_roles import get_account_role, is_non_ingest_role
from app.services.savepath_reanchor import (
    compute_reanchored_savepath, find_account_managed_root, is_cloud_path_within, normalize_cloud_path, reanchor_blocked,
)
from app.services.task_share_links import STATUS_INVALID, load_share_links, sanitize_shareurl


@dataclass(frozen=True)
class Target:
    account_id: int
    name: str
    drive: str
    epoch: int
    path: str
    extra: dict


def valid_saved_fid(fid, source_fid=None) -> bool:
    if isinstance(fid, bool) or not isinstance(fid, (str, int)):
        return False
    token = str(fid).strip().casefold()
    if not anchored(1, token) or token == str(source_fid or "").strip().casefold():
        return False
    if re.fullmatch(r"[+-]?\d+", token):
        return int(token) > 0
    return token not in {"undefined", "nan"} and not token.startswith(("temp:", "temp_", "tmp:", "pending:"))


def json_object(raw):
    if isinstance(raw, dict):
        return dict(raw)
    try:
        obj = json.loads(raw or "{}")
    except (TypeError, ValueError) as exc:
        logging.getLogger(__name__).debug("忽略无法解析的追剧配置 (%s)", type(exc).__name__)
        return {}
    return obj if isinstance(obj, dict) else {}


def restricted_role(account):
    return is_non_ingest_role(get_account_role(account))


def backup_urls(task):
    if task.task_type != "drama" or not task.id or not task.shareurl:
        return []
    drive = AdapterRegistry.detect_drive_type(task.shareurl)
    return [link["url"] for link in load_share_links(task)
            if drive and link["status"] != STATUS_INVALID
            and AdapterRegistry.detect_drive_type(link["url"]) not in (None, "", "magnet", drive)]


def _credentials(cfg):
    def present(key):
        value = cfg.get(key)
        return isinstance(value, str) and bool(value.strip()) and not is_masked_secret_placeholder(value)

    return (any(present(key) for key in (
        "cookie", "cookiejar", "ssoncookie", "authorization", "token", "refresh_token",
        "access_token", "open_access_token", "open_refresh_token", "query_token",
    )) or (present("username") and present("password"))
        or (present("open_client_id") and present("open_client_secret")))


def _usable(account):
    from app.services.account_selector import is_account_level_error, is_in_cooldown

    if not account.enabled or not account.name.strip():
        return False
    if is_in_cooldown(account.name) or is_account_level_error(account.last_error) == "auth":
        return False
    if (account.probe_fail_count or 0) >= 2 or (account.runtime_status or "").strip().lower() in {
        "error", "invalid", "expired", "inactive", "disabled", "frozen", "failed", "offline",
        "unauthorized", "auth_failed", "login_failed", "invalid_cookie", "cookie_expired",
    }:
        return False
    if restricted_role(account):
        return False
    # 已有配置时它是唯一凭据来源，空字段表示撤销，不能复用残留 cookie。
    if account.config_json is not None:
        return _credentials(json_object(account.config_json))
    meta = AdapterRegistry.get_drive_type_meta(account.drive_type)
    if meta.get("config_format") != "kv" or getattr(account, "_config_json_stored", None):
        return False
    return _credentials(AdapterRegistry.deserialize_cookie(account.drive_type, account.cookie))


def needs_initial_account(db, task, extra):
    """未选账号且尚无结构化配置的旧安装可仅登记链接，不能自动绑定残留 Cookie。"""
    if getattr(task, "account_name", None) or extra.get("preferred_accounts"):
        return True
    return any(not a.enabled or a.config_json is not None or restricted_role(a) or _usable(a)
               for a in db.scalars(select(DriveAccount)))


def matching_account(db, task, drive, extra):
    """按显式白名单、绑定账号或全局顺序复核实际可写账号。"""
    names = extra.get("preferred_accounts")
    bound = str(getattr(task, "account_name", None) or "").strip()
    if names is None or names == []:
        names = [bound] if bound else []
    return next((a.name for a in _accounts(db, drive, names)), None)


def _accounts(db, drive, preferred, lock_id=None):
    if preferred is not None and not isinstance(preferred, list):
        return []
    stmt = select(DriveAccount).where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == drive)
    if preferred:
        names = list(dict.fromkeys(name.strip() for name in preferred if isinstance(name, str) and name.strip()))
        stmt = stmt.where(DriveAccount.name.in_(names))
    if lock_id is not None:
        stmt = stmt.where(DriveAccount.id == lock_id).with_for_update()
    accounts = db.scalars(stmt.order_by(DriveAccount.priority, DriveAccount.is_default.desc(), DriveAccount.id)
                          .execution_options(populate_existing=True))
    eligible = [a for a in accounts if (not preferred or a.name in names) and _usable(a)]
    if preferred:
        eligible.sort(key=lambda a: names.index(a.name))
    return eligible


def _root(db, name, drive, mode):
    return find_account_managed_root(
        db, account_name=name, drive_type=drive, mode=mode, strict_account=True,
    )[0]


def _target(db, task, account, extra):
    meta = extra.get("savepath_auto")
    if reanchor_blocked(task.savepath, meta):
        return None
    mode = "library" if isinstance(meta, dict) and str(meta.get("mode")).strip().lower() == "library" else "transfer"
    root = _root(db, account.name, account.drive_type, mode)
    if not root or normalize_cloud_path(task.savepath) in ("", "/"):
        return None
    previous = _root(db, task.account_name, AdapterRegistry.detect_drive_type(task.shareurl), mode)
    path, updated, _ = compute_reanchored_savepath(
        current_savepath=task.savepath, savepath_auto=meta, target_drive_type=account.drive_type,
        target_root=root, known_other_roots=[previous],
    )
    if not is_cloud_path_within(path, root) or len(path) > 255:
        return None
    if updated is not None:
        extra = {**extra, "savepath_auto": updated}
    return Target(account.id, account.name, account.drive_type, account.credential_epoch, path, extra)


def targets(db, task, url, *, lock_id=None):
    drive = AdapterRegistry.detect_drive_type(url)
    if not drive or drive in ("magnet", AdapterRegistry.detect_drive_type(task.shareurl)):
        return []
    extra = json_object(task.extra_json)
    eligible = _accounts(db, drive, extra.get("preferred_accounts"), lock_id)
    return [target for a in eligible if (target := _target(db, task, a, extra)) is not None]


def backup_error(db, task, url):
    from app.services.invalid_share_links import list_invalid_shareurls
    from app.services.task_share_links import MAX_SHARE_LINKS

    url = sanitize_shareurl(url)
    links = load_share_links(task)
    if not url or url in list_invalid_shareurls(db, shareurls=[url]) or not targets(db, task, url):
        return "备用账号不可用或无法确定保存目录，保留原任务设置"
    existing = next((x for x in links if x["url"] == url), None)
    if existing:
        return "备用链接已失效，保留原任务设置" if existing["status"] == STATUS_INVALID else None
    if len(links) >= MAX_SHARE_LINKS and not any(
            x["status"] == STATUS_INVALID and x["url"] != task.shareurl for x in links):
        return "备用链接已满，保留原任务设置"
    return None


def stage_backup(db, task, url, failed):
    """搜源只能登记跨盘备链。实际换主链须在任务执行器中拿到转存回执。"""
    from app.services.task_share_links import new_link, save_share_links

    url = sanitize_shareurl(url)
    if error := backup_error(db, task, url):
        return dict(checked=True, updated=False, reason=error)
    links = load_share_links(task)
    existing = next((x for x in links if x["url"] == url), None)
    if existing is None:
        save_share_links(db, task, [*links, new_link(url, source="auto_search")])
    return dict(checked=True, updated=False, queued=bool(failed), reason="cross_drive_backup",
                db_changed=existing is None)
