"""F-043 备份与恢复一体化 + F-050 配置即代码导出/导入 + F-048 安全状态汇总。"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any
import zipfile

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.crypto import is_encrypted
from app.core.net_safety import mask_secrets
from app.core.settings import settings
from app.core.version import APP_BRAND, APP_VERSION
from app.models.category_rule import CategoryRule
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.notification_setting import NotificationSetting
from app.models.refresh_token import RefreshToken
from app.models.system_config import SystemConfig
from app.models.workflow import Workflow
from app.services import operation_logs, quota_scheduler

logger = logging.getLogger(__name__)

_BACKUP_FILENAME_RE = re.compile(r"^cloudautostrm-backup-[0-9]{8}-[0-9]{6}(?:-[A-Za-z0-9_-]{1,24})?\.zip$")

_DECLARATIVE_CONFIG_SECTIONS: tuple[str, ...] = (
    "system_configs",
    "quota_scheduler",
    "monitor_sources",
    "monitor_organize_tasks",
    "category_rules",
    "workflows",
    "media_targets",
    "notification_channels",
)


def backup_dir() -> Path:
    root = Path(settings.resolved_app_data_dir) / "backups"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError as exc:
        logger.debug("设置 backups 目录 700 权限略过: %s", exc)
    return root


def validate_backup_filename(filename: str) -> Path:
    name = str(filename or "").strip()
    if not _BACKUP_FILENAME_RE.match(name) or "/" in name or "\\" in name or ".." in name:
        raise ValueError("非法的备份文件名")
    target = (backup_dir() / name).resolve()
    if target.parent != backup_dir().resolve():
        raise ValueError("非法路径")
    return target


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_sqlite_path() -> Path | None:
    url = str(settings.database_url or "")
    if not url.startswith("sqlite"):
        return None
    if ":memory:" in url:
        return None
    raw = url.split("///", 1)[-1] if "///" in url else ""
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = (Path(settings.resolved_app_data_dir).parent / p).resolve()
    return p if p.exists() and p.is_file() else None


# ---------------------------------------------------------------- F-050 配置即代码


_SENSITIVE_FIELD_TOKENS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "cookie",
    "api_key",
    "apikey",
    "private_key",
    "session_string",
    "api_hash",
    "aes_key",
    "encoding_aes_key",
    "corp_secret",
    "bot_token",
    "webhook_url",
    "authorization",
    "p256dh",
    "auth",
    "passphrase",
    "access_key",
)

_SENSITIVE_SYS_CONFIG_KEYS: set[str] = {
    "webpush_vapid",
}

_URL_CRED_RE = re.compile(r"(https?|socks5h?|socks4a?)://([^/\s:@]+):([^/\s@]+)@", re.I)


def _is_sensitive_field_name(key: str) -> bool:
    kl = str(key or "").strip().lower()
    if not kl:
        return False
    if kl in ("auth_ms", "is_auth", "auth_mode", "auth_type", "auto_auth", "has_token", "has_secret", "has_api_key", "has_corp_secret", "has_encoding_aes_key"):
        return False
    return any(tok in kl for tok in _SENSITIVE_FIELD_TOKENS)


def _redact_nested_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if _is_sensitive_field_name(str(k)):
                out[k] = "***" if v not in (None, "") else v
            else:
                out[k] = _redact_nested_secrets(v)
        return out
    if isinstance(obj, list):
        return [_redact_nested_secrets(item) for item in obj]
    if isinstance(obj, str):
        s = _URL_CRED_RE.sub(r"\1://***:***@", obj)
        return mask_secrets(s)
    return obj


def _redact_system_config_value(config_key: str, raw_val: str | None) -> str | None:
    if raw_val is None:
        return None
    kl = str(config_key or "").strip().lower()
    if kl in _SENSITIVE_SYS_CONFIG_KEYS or any(w in kl for w in ("secret", "token", "key", "password")):
        return "***"
    text = str(raw_val)
    if not text.strip():
        return text
    try:
        parsed = json.loads(text)
    except Exception:
        return mask_secrets(_URL_CRED_RE.sub(r"\1://***:***@", text))
    return json.dumps(_redact_nested_secrets(parsed), ensure_ascii=False)


def export_declarative_config(db: Session, *, include_secrets: bool = False) -> dict[str, Any]:
    """导出可复现的声明式系统配置（支持 JSON/YAML 序列化与 dry-run 差异导入）。"""
    sources = list(db.scalars(select(MonitorSource).order_by(MonitorSource.id.asc())).all())
    src_name_by_id = {int(s.id): s.name for s in sources}
    tasks = list(db.scalars(select(MonitorOrganizeTask).order_by(MonitorOrganizeTask.id.asc())).all())
    rules = list(
        db.scalars(select(CategoryRule).order_by(CategoryRule.media_type.asc(), CategoryRule.sort_order.asc(), CategoryRule.id.asc())).all()
    )
    workflows = list(db.scalars(select(Workflow).order_by(Workflow.id.asc())).all())
    targets = list(db.scalars(select(ExternalMediaTarget).order_by(ExternalMediaTarget.id.asc())).all())
    notifs = list(db.scalars(select(NotificationSetting).order_by(NotificationSetting.id.asc())).all())
    sys_cfgs = {
        r.config_key: (r.config_json if include_secrets else _redact_system_config_value(r.config_key, r.config_json))
        for r in db.scalars(select(SystemConfig).order_by(SystemConfig.config_key.asc())).all()
    }

    return {
        "schema_version": 1,
        "app": APP_BRAND,
        "version": APP_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "include_secrets": bool(include_secrets),
        "system_configs": sys_cfgs,
        "quota_scheduler": quota_scheduler.load_quota_config(db),
        "monitor_sources": [
            {
                "name": s.name,
                "source_type": s.source_type,
                "account_name": s.account_name,
                "dir_path": s.dir_path,
                "enabled": bool(s.enabled),
            }
            for s in sources
        ],
        "monitor_organize_tasks": [
            {
                "name": t.name,
                "source_name": src_name_by_id.get(int(t.source_id), ""),
                "target_root": t.target_root,
                "mode": t.mode,
                "action_type": t.action_type,
                "media_type": t.media_type,
                "dir_layout": t.dir_layout,
                "conflict_policy": t.conflict_policy,
                "use_tmdb": bool(t.use_tmdb),
                "ai_enabled": bool(t.ai_enabled),
                "period_tag": bool(t.period_tag),
                "clean_empty_dirs": bool(t.clean_empty_dirs),
                "dedupe_policy": t.dedupe_policy,
                "move_sidecars": bool(t.move_sidecars),
                "post_actions_json": t.post_actions_json,
                "enabled": bool(t.enabled),
            }
            for t in tasks
        ],
        "category_rules": [
            {
                "media_type": r.media_type,
                "name": r.name,
                "target": r.target,
                "sort_order": int(r.sort_order or 0),
                "match_json": r.match_json,
            }
            for r in rules
        ],
        "workflows": [
            {
                "name": w.name,
                "description": w.description,
                "enabled": bool(w.enabled),
                "trigger_type": w.trigger_type,
                "crontab": w.crontab,
                "timezone": w.timezone,
                "hook_task_uids_json": w.hook_task_uids_json,
                "hook_require_new_files": bool(w.hook_require_new_files),
                "on_failure": w.on_failure,
                "steps_json": w.steps_json,
            }
            for w in workflows
        ],
        "media_targets": [
            {
                "name": mt.name,
                "kind": mt.kind,
                "url": mt.url,
                "library_id_or_path": mt.library_id_or_path,
                "path_prefix": mt.path_prefix,
                "enabled": bool(mt.enabled),
                "token": mt.token if include_secrets else ("***" if mt.token else None),
            }
            for mt in targets
        ],
        "notification_channels": [
            {
                "channel": getattr(n, "channel", None) or getattr(n, "provider", None) or str(n.id),
                "enabled": bool(getattr(n, "enabled", False)),
            }
            for n in notifs
        ],
    }


def import_declarative_config(db: Session, config: dict[str, Any], *, dry_run: bool = True) -> dict[str, Any]:
    """F-050: 按名称幂等导入声明式配置；默认 dry_run=True 输出变更预览差异。"""
    if not isinstance(config, dict):
        raise ValueError("配置必须是 JSON 对象")

    diff: dict[str, dict[str, int]] = {
        section: {"create": 0, "update": 0, "unchanged": 0}
        for section in _DECLARATIVE_CONFIG_SECTIONS
    }

    # 0. SystemConfig 键值对（忽略脱敏占位符 "***"）
    if isinstance(config.get("system_configs"), dict):
        existing_sc = {r.config_key: r for r in db.scalars(select(SystemConfig)).all()}
        for k, v in config["system_configs"].items():
            key = str(k or "").strip()[:64]
            if not key or v == "***":
                continue
            val_str = str(v) if v is not None else ""
            if key in existing_sc:
                if existing_sc[key].config_json != val_str:
                    diff["system_configs"]["update"] += 1
                    if not dry_run:
                        existing_sc[key].config_json = val_str
                else:
                    diff["system_configs"]["unchanged"] += 1
            else:
                diff["system_configs"]["create"] += 1
                if not dry_run:
                    db.add(SystemConfig(config_key=key, config_json=val_str))

    # 1. 配额中心配置
    if isinstance(config.get("quota_scheduler"), dict):
        cur_q = quota_scheduler.load_quota_config(db)
        nxt_q = quota_scheduler._normalize_config(config["quota_scheduler"])
        if cur_q != nxt_q:
            diff["quota_scheduler"]["update"] = 1
            if not dry_run:
                quota_scheduler.save_quota_config(db, nxt_q)
        else:
            diff["quota_scheduler"]["unchanged"] = 1

    # 2. 监控源（按 name 幂等合并）
    existing_sources = {s.name: s for s in db.scalars(select(MonitorSource)).all()}
    for item in config.get("monitor_sources") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        name = str(item["name"]).strip()
        if name in existing_sources:
            row = existing_sources[name]
            changed = (
                row.dir_path != str(item.get("dir_path") or row.dir_path)
                or row.account_name != str(item.get("account_name") or row.account_name)
                or bool(row.enabled) != bool(item.get("enabled", True))
            )
            if changed:
                diff["monitor_sources"]["update"] += 1
                if not dry_run:
                    row.dir_path = str(item.get("dir_path") or row.dir_path)
                    row.account_name = str(item.get("account_name") or "")
                    row.enabled = bool(item.get("enabled", True))
            else:
                diff["monitor_sources"]["unchanged"] += 1
        else:
            diff["monitor_sources"]["create"] += 1
            if not dry_run:
                db.add(
                    MonitorSource(
                        name=name,
                        source_type=str(item.get("source_type") or "account"),
                        account_name=str(item.get("account_name") or ""),
                        dir_path=str(item.get("dir_path") or "/"),
                        enabled=bool(item.get("enabled", True)),
                    )
                )

    # 3. 工作流（按 name 幂等合并）
    existing_wfs = {w.name: w for w in db.scalars(select(Workflow)).all()}
    import uuid

    for item in config.get("workflows") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        name = str(item["name"]).strip()
        steps_json = str(item.get("steps_json") or "[]")
        if name in existing_wfs:
            row = existing_wfs[name]
            if row.steps_json != steps_json or bool(row.enabled) != bool(item.get("enabled", True)):
                diff["workflows"]["update"] += 1
                if not dry_run:
                    row.steps_json = steps_json
                    row.enabled = bool(item.get("enabled", True))
                    row.crontab = item.get("crontab")
                    row.on_failure = str(item.get("on_failure") or row.on_failure or "stop")
            else:
                diff["workflows"]["unchanged"] += 1
        else:
            diff["workflows"]["create"] += 1
            if not dry_run:
                db.add(
                    Workflow(
                        uid=uuid.uuid4().hex,
                        name=name,
                        description=item.get("description"),
                        enabled=bool(item.get("enabled", True)),
                        trigger_type=str(item.get("trigger_type") or "manual"),
                        crontab=item.get("crontab"),
                        timezone=str(item.get("timezone") or "Asia/Shanghai"),
                        hook_task_uids_json=item.get("hook_task_uids_json"),
                        hook_require_new_files=bool(item.get("hook_require_new_files", True)),
                        on_failure=str(item.get("on_failure") or "stop"),
                        steps_json=steps_json,
                    )
                )

    # 4. R2-97: 监控整理任务（按 name 幂等合并，依赖 monitor_sources）
    if not dry_run:
        db.flush()
    src_by_name = {s.name: s for s in db.scalars(select(MonitorSource)).all()}
    existing_org_tasks = {t.name: t for t in db.scalars(select(MonitorOrganizeTask)).all()}
    for item in config.get("monitor_organize_tasks") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        name = str(item["name"]).strip()
        src_name = str(item.get("source_name") or "").strip()
        src_obj = src_by_name.get(src_name)
        if name in existing_org_tasks:
            row = existing_org_tasks[name]
            target_root = str(item.get("target_root") or row.target_root or "")
            post_json = item.get("post_actions_json")
            changed = (
                row.target_root != target_root
                or row.mode != str(item.get("mode") or row.mode)
                or bool(row.enabled) != bool(item.get("enabled", True))
                or row.post_actions_json != post_json
            )
            if changed:
                diff["monitor_organize_tasks"]["update"] += 1
                if not dry_run:
                    row.target_root = target_root
                    row.mode = str(item.get("mode") or row.mode)
                    row.action_type = str(item.get("action_type") or row.action_type or "move")
                    row.media_type = str(item.get("media_type") or row.media_type or "auto")
                    row.dir_layout = str(item.get("dir_layout") or row.dir_layout or "auto")
                    row.conflict_policy = str(item.get("conflict_policy") or row.conflict_policy or "skip")
                    row.use_tmdb = bool(item.get("use_tmdb", True))
                    row.ai_enabled = bool(item.get("ai_enabled", True))
                    row.period_tag = bool(item.get("period_tag", True))
                    row.clean_empty_dirs = bool(item.get("clean_empty_dirs", False))
                    row.dedupe_policy = str(item.get("dedupe_policy") or row.dedupe_policy or "off")
                    row.move_sidecars = bool(item.get("move_sidecars", False))
                    row.post_actions_json = post_json
                    row.enabled = bool(item.get("enabled", True))
                    if src_obj is not None:
                        row.source_id = int(src_obj.id)
            else:
                diff["monitor_organize_tasks"]["unchanged"] += 1
        else:
            if src_obj is None and not dry_run:
                continue
            diff["monitor_organize_tasks"]["create"] += 1
            if not dry_run and src_obj is not None:
                db.add(
                    MonitorOrganizeTask(
                        name=name,
                        source_id=int(src_obj.id),
                        target_root=str(item.get("target_root") or "/媒体库"),
                        mode=str(item.get("mode") or "dry_run"),
                        action_type=str(item.get("action_type") or "move"),
                        media_type=str(item.get("media_type") or "auto"),
                        dir_layout=str(item.get("dir_layout") or "auto"),
                        conflict_policy=str(item.get("conflict_policy") or "skip"),
                        use_tmdb=bool(item.get("use_tmdb", True)),
                        ai_enabled=bool(item.get("ai_enabled", True)),
                        period_tag=bool(item.get("period_tag", True)),
                        clean_empty_dirs=bool(item.get("clean_empty_dirs", False)),
                        dedupe_policy=str(item.get("dedupe_policy") or "off"),
                        move_sidecars=bool(item.get("move_sidecars", False)),
                        post_actions_json=item.get("post_actions_json"),
                        enabled=bool(item.get("enabled", True)),
                    )
                )

    # 5. R2-97: 分类规则（按 (media_type, name) 幂等合并）
    existing_rules = {(r.media_type, r.name): r for r in db.scalars(select(CategoryRule)).all()}
    for item in config.get("category_rules") or []:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("media_type") or "").strip()
        rname = str(item.get("name") or "").strip()
        if not mtype or not rname:
            continue
        key = (mtype, rname)
        target_dir = str(item.get("target") or "")
        sort_order = int(item.get("sort_order") or 0)
        match_json = str(item.get("match_json") or "{}")
        if key in existing_rules:
            row = existing_rules[key]
            if row.target != target_dir or int(row.sort_order or 0) != sort_order or (row.match_json or "{}") != match_json:
                diff["category_rules"]["update"] += 1
                if not dry_run:
                    row.target = target_dir
                    row.sort_order = sort_order
                    row.match_json = match_json
            else:
                diff["category_rules"]["unchanged"] += 1
        else:
            diff["category_rules"]["create"] += 1
            if not dry_run:
                db.add(
                    CategoryRule(
                        media_type=mtype,
                        name=rname,
                        target=target_dir,
                        sort_order=sort_order,
                        match_json=match_json,
                    )
                )

    # 6. R2-97: 外部媒体库目标（按 name 幂等合并；token 为 "***" 时保留现有真值不覆盖）
    existing_targets = {mt.name: mt for mt in db.scalars(select(ExternalMediaTarget)).all()}
    for item in config.get("media_targets") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        tname = str(item["name"]).strip()
        turl = str(item.get("url") or "").strip()
        tkind = str(item.get("kind") or "emby").strip()
        tlib = item.get("library_id_or_path")
        tprefix = item.get("path_prefix")
        tenabled = bool(item.get("enabled", True))
        raw_tok = item.get("token")
        tok_valid = raw_tok if (isinstance(raw_tok, str) and raw_tok and raw_tok != "***") else None
        if tname in existing_targets:
            row = existing_targets[tname]
            changed = (
                row.kind != tkind
                or row.url != turl
                or row.library_id_or_path != tlib
                or row.path_prefix != tprefix
                or bool(row.enabled) != tenabled
                or (tok_valid is not None and row.token != tok_valid)
            )
            if changed:
                diff["media_targets"]["update"] += 1
                if not dry_run:
                    row.kind = tkind
                    row.url = turl
                    row.library_id_or_path = tlib
                    row.path_prefix = tprefix
                    row.enabled = tenabled
                    if tok_valid is not None:
                        row.token = tok_valid
            else:
                diff["media_targets"]["unchanged"] += 1
        else:
            diff["media_targets"]["create"] += 1
            if not dry_run:
                db.add(
                    ExternalMediaTarget(
                        name=tname,
                        kind=tkind,
                        url=turl,
                        library_id_or_path=tlib,
                        path_prefix=tprefix,
                        enabled=tenabled,
                        token=tok_valid,
                    )
                )

    # 7. R2-97: 通知渠道开关状态（同步到 NotificationSetting.__channel_enabled）
    notif_items = [x for x in (config.get("notification_channels") or []) if isinstance(x, dict)]
    if notif_items:
        from app.services.notifications.settings import get_or_create_notification_setting, load_notification_config, update_notification_setting

        n_row = get_or_create_notification_setting(db)
        n_cfg = load_notification_config(n_row)
        enabled_map = dict(n_cfg.get("__channel_enabled") or {}) if isinstance(n_cfg.get("__channel_enabled"), dict) else {}
        updated_map = dict(enabled_map)
        for item in notif_items:
            ch_key = str(item.get("channel") or "").strip()
            if not ch_key or ch_key.isdigit():
                continue
            want = bool(item.get("enabled", False))
            if ch_key in enabled_map:
                if bool(enabled_map[ch_key]) != want:
                    diff["notification_channels"]["update"] += 1
                    updated_map[ch_key] = want
                else:
                    diff["notification_channels"]["unchanged"] += 1
            else:
                diff["notification_channels"]["create"] += 1
                updated_map[ch_key] = want
        if not dry_run and updated_map != enabled_map:
            n_cfg["__channel_enabled"] = updated_map
            update_notification_setting(db, config=n_cfg)

    if not dry_run:
        db.flush()
        operation_logs.write_operation_log(
            db,
            module="backup",
            action="config_import",
            status="success",
            summary=f"声明式配置导入完成：{json.dumps(diff, ensure_ascii=False)}",
            detail=diff,
        )
    return {"ok": True, "dry_run": bool(dry_run), "diff": diff, "applied": {} if dry_run else diff}


# ---------------------------------------------------------------- F-043 备份快照创建/列表/恢复


_BACKUP_SECRET_CONFIG_KEYS = {
    "cookie",
    "password",
    "passwd",
    "authorization",
    "ssoncookie",
    "cookiejar",
    "refresh_token",
    "access_token",
    "query_token",
    "token",
    "secret",
    "api_key",
    "client_secret",
    "bot_token",
}


def _scrub_sqlite_snapshot_secrets(conn: sqlite3.Connection) -> None:
    """v2.38.0 凭据硬化：include_secrets=False 时对临时快照副本全表脱敏，不触碰线上主库。"""
    cur = conn.cursor()
    tables = {row[0] for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    def _table_cols(tbl: str) -> set[str]:
        return {str(r[1]) for r in cur.execute(f'PRAGMA table_info("{tbl}")').fetchall()}

    if "drive_accounts" in tables:
        rows = cur.execute("SELECT id, config_json FROM drive_accounts").fetchall()
        for acc_id, raw_cfg in rows:
            cleaned_cfg: dict[str, Any] = {}
            if raw_cfg:
                try:
                    parsed = json.loads(raw_cfg)
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            kl = str(k).lower()
                            if kl in _BACKUP_SECRET_CONFIG_KEYS or any(
                                w in kl for w in ("cookie", "password", "token", "secret", "authorization")
                            ):
                                continue
                            cleaned_cfg[k] = v
                except Exception as exc:
                    logger.debug("脱敏备份副本 drive_accounts.config_json 失败 id=%s err=%s", acc_id, exc)
            cur.execute(
                "UPDATE drive_accounts SET cookie = '', config_json = ? WHERE id = ?",
                (json.dumps(cleaned_cfg, ensure_ascii=False), acc_id),
            )
    if "drive_account_token_locks" in tables:
        cur.execute("DELETE FROM drive_account_token_locks")
    for mt_tbl in ("external_media_targets", "media_targets"):
        if mt_tbl in tables:
            cols = _table_cols(mt_tbl)
            sets = [f"{c} = ''" for c in ("token", "password", "secret", "api_key") if c in cols]
            if sets:
                cur.execute(f"UPDATE {mt_tbl} SET " + ", ".join(sets))
    if "notification_settings" in tables:
        cur.execute("UPDATE notification_settings SET config_json = '{}' WHERE config_json IS NOT NULL")
    if "system_configs" in tables:
        sc_rows = cur.execute("SELECT id, config_key, config_json FROM system_configs").fetchall()
        for sc_id, sc_key, sc_raw in sc_rows:
            if sc_raw is None:
                continue
            if is_encrypted(sc_raw):
                cur.execute("UPDATE system_configs SET config_json = '{}' WHERE id = ?", (sc_id,))
            else:
                redacted = _redact_system_config_value(str(sc_key or ""), str(sc_raw))
                cur.execute("UPDATE system_configs SET config_json = ? WHERE id = ?", (redacted, sc_id))
    if "users" in tables:
        cur.execute("UPDATE users SET hashed_password = ''")
    if "refresh_tokens" in tables:
        cur.execute("DELETE FROM refresh_tokens")
    if "workflows" in tables:
        cols = _table_cols("workflows")
        if "webhook_token" in cols:
            cur.execute("UPDATE workflows SET webhook_token = NULL WHERE webhook_token IS NOT NULL")
    if "push_subscriptions" in tables:
        cur.execute("DELETE FROM push_subscriptions")
    if "tmdb_settings" in tables:
        cur.execute("UPDATE tmdb_settings SET config_json = '{}' WHERE config_json IS NOT NULL")
    if "openlist_settings" in tables:
        cols = _table_cols("openlist_settings")
        if "token" in cols:
            cur.execute("UPDATE openlist_settings SET token = NULL WHERE token IS NOT NULL")
    if "resource_search_sources" in tables:
        rs_rows = cur.execute("SELECT id, config_json FROM resource_search_sources").fetchall()
        for rs_id, rs_raw in rs_rows:
            if not rs_raw:
                continue
            try:
                parsed = json.loads(rs_raw)
                cleaned = _redact_nested_secrets(parsed)
                cur.execute(
                    "UPDATE resource_search_sources SET config_json = ? WHERE id = ?",
                    (json.dumps(cleaned, ensure_ascii=False), rs_id),
                )
            except Exception as exc:
                logger.debug("脱敏备份副本 resource_search_sources 失败 id=%s err=%s", rs_id, exc)
                cur.execute("UPDATE resource_search_sources SET config_json = '{}' WHERE id = ?", (rs_id,))
    if "hdhive_accounts" in tables:
        cols = _table_cols("hdhive_accounts")
        sets = [f"{c} = NULL" for c in ("app_secret", "access_token", "refresh_token") if c in cols]
        if sets:
            cur.execute("UPDATE hdhive_accounts SET " + ", ".join(sets))
    for cfg_tbl in ("plugin_configs", "sync_plugin_configs", "subreq_channel_states"):
        if cfg_tbl in tables:
            cur.execute(f"UPDATE {cfg_tbl} SET config_json = '{{}}' WHERE config_json IS NOT NULL")
    if "subreq_requests" in tables:
        cols = _table_cols("subreq_requests")
        if "reply_token" in cols:
            cur.execute("UPDATE subreq_requests SET reply_token = NULL WHERE reply_token IS NOT NULL")
    if "dl302_settings" in tables:
        cols = _table_cols("dl302_settings")
        if "config_kv" in cols:
            from app.services.dl302_settings import (
                DL302_DL2_URL_TOKEN_KEY,
                parse_dl302_config_kv,
                serialize_dl302_config_kv,
            )

            dl_rows = cur.execute("SELECT id, config_kv FROM dl302_settings").fetchall()
            for dl_id, dl_kv in dl_rows:
                if not dl_kv:
                    continue
                kv_map = parse_dl302_config_kv(str(dl_kv))
                if DL302_DL2_URL_TOKEN_KEY in kv_map:
                    kv_map.pop(DL302_DL2_URL_TOKEN_KEY, None)
                    cur.execute(
                        "UPDATE dl302_settings SET config_kv = ? WHERE id = ?",
                        (serialize_dl302_config_kv(kv_map), dl_id),
                    )
    conn.commit()
    try:
        conn.execute("VACUUM")
    except Exception as exc:
        logger.debug("脱敏备份副本 VACUUM 略过: %s", exc)


def create_backup_snapshot(db: Session, *, tag: str | None = None, include_secrets: bool = False) -> dict[str, Any]:
    """创建一致性 ZIP 备份快照（默认 include_secrets=False 不含 secrets.json 与 cookie/token 凭据）。"""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    clean_tag = re.sub(r"[^A-Za-z0-9_-]+", "", str(tag or "").strip())[:24]
    filename = f"cloudautostrm-backup-{ts}{('-' + clean_tag) if clean_tag else ''}.zip"
    target = backup_dir() / filename

    config_bytes = json.dumps(export_declarative_config(db, include_secrets=False), ensure_ascii=False, indent=2).encode("utf-8")
    checksums: dict[str, str] = {"config_export.json": _sha256_bytes(config_bytes)}
    included_files: list[str] = ["config_export.json"]

    sqlite_path = _resolve_sqlite_path()
    secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_zip = Path(tmpdir) / filename
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("config_export.json", config_bytes)

            if sqlite_path is not None and sqlite_path.exists():
                snap_db = Path(tmpdir) / "database.sqlite3"
                src_conn = sqlite3.connect(str(sqlite_path))
                dst_conn = sqlite3.connect(str(snap_db))
                try:
                    src_conn.backup(dst_conn)
                    if not include_secrets:
                        _scrub_sqlite_snapshot_secrets(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                db_bytes = snap_db.read_bytes()
                zf.writestr("database.sqlite3", db_bytes)
                checksums["database.sqlite3"] = _sha256_bytes(db_bytes)
                included_files.append("database.sqlite3")

            if include_secrets and secrets_path.exists() and secrets_path.is_file():
                sec_bytes = secrets_path.read_bytes()
                zf.writestr("secrets.json", sec_bytes)
                checksums["secrets.json"] = _sha256_bytes(sec_bytes)
                included_files.append("secrets.json")

            all_archive_files = [*included_files, "manifest.json"]
            manifest = {
                "app": APP_BRAND,
                "version": APP_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "include_secrets": bool(include_secrets),
                "files": all_archive_files,
                "sha256": checksums,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))

        target.write_bytes(tmp_zip.read_bytes())
        try:
            os.chmod(target, 0o600)
        except OSError as exc:
            logger.debug("设置备份文件 600 权限略过: %s", exc)

    size_bytes = target.stat().st_size
    operation_logs.write_operation_log(
        db,
        module="backup",
        action="snapshot_create",
        status="success",
        target_type="backup",
        target_name=filename,
        summary=f"备份快照已生成：{filename}（{round(size_bytes / 1024, 1)} KB，含 {len(all_archive_files)} 项）",
        detail={"filename": filename, "size_bytes": size_bytes, "files": all_archive_files},
    )
    return {
        "ok": True,
        "filename": filename,
        "size_bytes": size_bytes,
        "files": all_archive_files,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def list_backup_snapshots() -> list[dict[str, Any]]:
    root = backup_dir()
    items: list[dict[str, Any]] = []
    for p in sorted(root.glob("cloudautostrm-backup-*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
        if not _BACKUP_FILENAME_RE.match(p.name):
            continue
        st = p.stat()
        manifest: dict[str, Any] = {}
        archive_names: list[str] = []
        try:
            with zipfile.ZipFile(p, "r") as zf:
                archive_names = list(zf.namelist())
                if "manifest.json" in archive_names:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except Exception:
            manifest = {}
        listed_files = list(manifest.get("files") or [])
        # R2-96: 确保 manifest.json 一并列在 files 数组中与 zip 内文件数对齐
        if "manifest.json" in archive_names and "manifest.json" not in listed_files:
            listed_files.append("manifest.json")
        items.append(
            {
                "filename": p.name,
                "size_bytes": st.st_size,
                "created_at": manifest.get("created_at") or datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                "version": manifest.get("version") or "unknown",
                "files": listed_files,
            }
        )
    return items


def _inspect_sqlite_snapshot(db_bytes: bytes) -> dict[str, Any]:
    """校验备份包内 SQLite 快照完整性并统计核心业务表记录数。"""
    summary: dict[str, Any] = {
        "integrity_ok": False,
        "integrity_message": "",
        "size_bytes": len(db_bytes),
        "tables": {},
    }
    key_tables = (
        "tasks",
        "drive_accounts",
        "monitor_sources",
        "monitor_organize_tasks",
        "workflows",
        "operation_logs",
        "playback_records",
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        snap_path = Path(tmpdir) / "inspect.sqlite3"
        snap_path.write_bytes(db_bytes)
        conn = sqlite3.connect(str(snap_path))
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            msg = str(row[0]) if row else "unknown"
            summary["integrity_ok"] = msg.lower() == "ok"
            summary["integrity_message"] = msg
            existing = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            counts: dict[str, int] = {}
            for tbl in key_tables:
                if tbl in existing:
                    cnt_row = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()
                    counts[tbl] = int(cnt_row[0] if cnt_row else 0)
            summary["tables"] = counts
        finally:
            conn.close()
    return summary


def restore_backup_snapshot(
    db: Session,
    filename: str,
    *,
    dry_run: bool = False,
    mode: str = "config_only",
    confirm: bool = False,
) -> dict[str, Any]:
    """R2-92: 校验备份清单 SHA256，显式支持 `config_only`（仅恢复 4 类配置）与 `full_database`（整库快照恢复）两种语义。"""
    norm_mode = str(mode or "config_only").strip().lower()
    if norm_mode not in {"config_only", "full_database"}:
        raise ValueError(f"不支持的恢复模式：{mode}（可选 config_only / full_database）")

    target = validate_backup_filename(filename)
    if not target.exists():
        raise FileNotFoundError(f"备份文件不存在：{filename}")

    db_bytes: bytes | None = None
    secrets_bytes: bytes | None = None
    with zipfile.ZipFile(target, "r") as zf:
        names = set(zf.namelist())
        if "manifest.json" not in names:
            raise ValueError("备份包缺少 manifest.json，拒绝恢复")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        expected_hashes = manifest.get("sha256") or {}
        for rel, exp in expected_hashes.items():
            if rel not in names:
                raise ValueError(f"备份包缺失文件：{rel}")
            actual = _sha256_bytes(zf.read(rel))
            if actual != exp:
                raise ValueError(f"备份文件校验失败（SHA256 不匹配）：{rel}")
        config_data = json.loads(zf.read("config_export.json").decode("utf-8")) if "config_export.json" in names else None
        if "database.sqlite3" in names:
            db_bytes = zf.read("database.sqlite3")
        if "secrets.json" in names:
            secrets_bytes = zf.read("secrets.json")

    has_db_snapshot = db_bytes is not None and len(db_bytes) > 0
    has_secrets = secrets_bytes is not None and len(secrets_bytes) > 0
    db_summary = _inspect_sqlite_snapshot(db_bytes) if has_db_snapshot and db_bytes is not None else None
    sqlite_target = _resolve_sqlite_path()
    can_full_restore = bool(has_db_snapshot and sqlite_target is not None and (db_summary or {}).get("integrity_ok"))

    sections_text = " / ".join(_DECLARATIVE_CONFIG_SECTIONS)
    sections_count = len(_DECLARATIVE_CONFIG_SECTIONS)
    mode_descriptions = [
        {
            "mode": "config_only",
            "label": "仅恢复配置（安全合并）",
            "available": config_data is not None,
            "scope": f"仅恢复 {sections_text} 共 {sections_count} 类声明式配置；不会覆盖追剧任务、网盘账号、订阅、运行日志与播放记录。",
        },
        {
            "mode": "full_database",
            "label": "整库快照恢复（完整灾备还原）",
            "available": can_full_restore,
            "scope": "完整恢复包内 database.sqlite3（以及 secrets.json，若存在），覆盖全部任务、账号、订阅、日志与播放记录；恢复前会自动备份当前数据库，完成后建议重启容器。",
        },
    ]

    if dry_run:
        preview = import_declarative_config(db, config_data or {}, dry_run=True) if config_data else {"diff": {}}
        vfiles = list(expected_hashes.keys())
        return {
            "ok": True,
            "dry_run": True,
            "filename": filename,
            "mode": norm_mode,
            "restore_mode": norm_mode,
            "has_database_snapshot": has_db_snapshot,
            "has_secrets": has_secrets,
            "can_full_database_restore": can_full_restore,
            "available_modes": mode_descriptions,
            "database_summary": db_summary,
            "files": vfiles,
            "verified_files": vfiles,
            "config_diff": preview.get("diff"),
            "warning": (
                "整库快照恢复将覆盖当前 SQLite 数据库内全部业务数据，必须传入 confirm=true 执行"
                if norm_mode == "full_database"
                else f"当前为「仅恢复配置」模式（仅同步 {sections_count} 类声明式配置，不还原数据库任务/账号/日志）；如需整库还原请选择 mode=full_database"
            ),
        }

    if norm_mode == "full_database":
        if not confirm:
            raise ValueError("整库快照恢复属于高危覆盖操作，必须显式传入 confirm=true")
        if not has_db_snapshot or db_bytes is None:
            raise ValueError("该备份包不含 database.sqlite3 整库快照，无法执行整库恢复")
        if not (db_summary or {}).get("integrity_ok"):
            raise ValueError(f"备份包内 SQLite 快照完整性校验未通过：{(db_summary or {}).get('integrity_message')}")
        if sqlite_target is None:
            raise ValueError("当前部署未使用本地 SQLite 文件数据库，无法执行 SQLite 整库快照恢复")

        pre_backup = create_backup_snapshot(db, tag="pre-restore", include_secrets=True)
        try:
            db.commit()
        except Exception:
            db.rollback()
        # 释放当前 SQLAlchemy 连接池，再用 SQLite 在线 backup API 原子写回数据库文件
        bind_engine = db.get_bind()
        db.close()
        if hasattr(bind_engine, "dispose"):
            bind_engine.dispose()

        with tempfile.TemporaryDirectory() as tmpdir:
            src_path = Path(tmpdir) / "restore_source.sqlite3"
            src_path.write_bytes(db_bytes)
            src_conn = sqlite3.connect(str(src_path))
            dst_conn = sqlite3.connect(str(sqlite_target))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()

        restored_items = ["database.sqlite3"]
        if secrets_bytes is not None:
            secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"
            secrets_path.write_bytes(secrets_bytes)
            restored_items.append("secrets.json")

        operation_logs.write_operation_log(
            None,
            module="backup",
            action="snapshot_restore_full",
            status="success",
            target_type="backup",
            target_name=filename,
            summary=f"已完成整库快照恢复 {filename}（恢复前已自动留存 {pre_backup['filename']}，建议重启服务）",
            detail={
                "filename": filename,
                "mode": "full_database",
                "pre_backup": pre_backup["filename"],
                "restored": restored_items,
                "database_summary": db_summary,
            },
        )
        return {
            "ok": True,
            "dry_run": False,
            "mode": "full_database",
            "restore_mode": "full_database",
            "filename": filename,
            "safety_backup": pre_backup["filename"],
            "pre_restore_backup": pre_backup["filename"],
            "restored": restored_items,
            "database_summary": db_summary,
            "restart_recommended": True,
            "message": f"已完成整库快照恢复（{filename}），恢复前安全快照：{pre_backup['filename']}，建议重启容器以确保内存缓存同步",
        }

    pre_backup = create_backup_snapshot(db, tag="pre-restore", include_secrets=True)
    import_res = import_declarative_config(db, config_data or {}, dry_run=False) if config_data else {"diff": {}}
    operation_logs.write_operation_log(
        db,
        module="backup",
        action="snapshot_restore",
        status="success",
        target_type="backup",
        target_name=filename,
        summary=f"已校验并恢复 {sections_count} 类声明式配置 {filename}（已自动留存恢复前快照 {pre_backup['filename']}）",
        detail={
            "filename": filename,
            "mode": "config_only",
            "pre_backup": pre_backup["filename"],
            "diff": import_res.get("diff"),
        },
    )
    return {
        "ok": True,
        "dry_run": False,
        "mode": "config_only",
        "restore_mode": "config_only",
        "filename": filename,
        "has_database_snapshot": has_db_snapshot,
        "safety_backup": pre_backup["filename"],
        "pre_restore_backup": pre_backup["filename"],
        "restored": ["config_export.json"],
        "config_diff": import_res.get("diff"),
        "message": f"已恢复 {sections_count} 类声明式配置（{filename}）；未覆盖数据库任务/账号/日志，如需整库还原请使用 mode=full_database",
    }


# ---------------------------------------------------------------- F-048 安全状态汇总


def get_security_status(db: Session) -> dict[str, Any]:
    accounts = list(db.scalars(select(DriveAccount)).all())
    encrypted_accounts = sum(1 for a in accounts if is_encrypted(a.cookie) or is_encrypted(a.config_json))
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    active_rows = list(db.scalars(select(RefreshToken).where(RefreshToken.revoked_at.is_(None))).all())
    active_sessions = sum(
        1
        for r in active_rows
        if r.expires_at is None
        or (r.expires_at.replace(tzinfo=None) if r.expires_at.tzinfo else r.expires_at) >= now_naive
    )
    encrypt_all = str(os.getenv("DRIVE_CREDENTIALS_ENCRYPT_ALL", "1") or "1").strip().lower() not in {"0", "false", "no", "off"}
    secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"
    return {
        "fernet_enabled": True,
        "secrets_file_exists": secrets_path.exists(),
        "encrypted_credentials_count": encrypted_accounts,
        "active_sessions_count": active_sessions,
        "app_version": APP_VERSION,
        "encrypt_all_drive_credentials": encrypt_all,
        "total_drive_accounts": len(accounts),
        "encrypted_drive_accounts": encrypted_accounts,
        "dl302_plaintext_note": "v2.33.0 起已全面采用纯 Python 302 引擎，所有网盘凭据默认全量 Fernet 加密存储（DRIVE_CREDENTIALS_ENCRYPT_ALL=1）。",
        "active_sessions": active_sessions,
        "expose_api_docs": bool(getattr(settings, "expose_api_docs", False)),
        "outbound_allow_loopback": bool(getattr(settings, "outbound_allow_loopback", False)),
        "backup_count": len(list_backup_snapshots()),
    }
