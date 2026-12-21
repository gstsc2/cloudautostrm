"""v2.58.0 Wave 1 (API-1): 协议漂移 Fail-Closed 校验、非空大目录归零断崖保护与去重告警。"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.drive_op import (
    ProtocolDriftError,
    account_health_gatekeeper,
)
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.drive_account_lsdir_cache import _escape_like, _normalize_parent_path, normalize_lsdir_items

logger = logging.getLogger(__name__)

# 仅部分缩减使用此最小基数。非豁免目录意外清空时，即使只有一条旧记录也须显式强制覆写。
CLIFF_DROP_MIN_EXISTING_ITEMS = 10

# 支持官方 OpenAPI 通道的网盘集合（当 web 通道疑似改版时给出切换引导）
_OPENAPI_CAPABLE_DRIVES = frozenset({"115", "123pan", "aliyun"})

_ITEM_FID_KEYS = ("fid", "fs_id", "file_id", "id", "fileId")
_ITEM_NAME_KEYS = ("file_name", "server_filename", "fileName", "name", "title")


def has_valid_listing_item_keys(item: dict[str, Any]) -> bool:
    """校验单条目录项同时具备显式 fid 与显式名称键（拒绝仅靠 _pick_name 回退 fid 掩盖字段改版）。"""
    has_fid = any(str(item.get(k) or "").strip() for k in _ITEM_FID_KEYS)
    has_name = any(str(item.get(k) or "").strip() for k in _ITEM_NAME_KEYS)
    return has_fid and has_name


def extract_listing_items_strict(
    action: str,
    resp: Any,
    *,
    drive_type: str = "",
    channel: str = "",
) -> list[dict[str, Any]]:
    """严格解析适配器 ls_dir 返回结构：

    - 明确区分「`data.list` 字段存在且为 `[]`（合法空目录）」与「HTTP 200 但缺 `data`/`list` 键或类型突变」；
    - 遇到非 dict 响应、`data` 缺失/非 dict、`list` 缺失/非 list 一律抛 `ProtocolDriftError`（Fail-Closed），
      绝不静默返回空列表把缓存或 STRM 扫空。
    """
    if not isinstance(resp, dict):
        raise ProtocolDriftError(
            f"{action} invalid response type: {type(resp).__name__}",
            drive_type=drive_type,
            channel=channel,
            reason="invalid_response_type",
        )
    if bool(resp.get("protocol_drift")):
        raise ProtocolDriftError(
            f"{action} protocol_drift: {resp.get('message') or 'adapter_schema_drift'}",
            drive_type=drive_type,
            channel=channel,
            reason=str(resp.get("protocol_drift_reason") or "adapter_schema_drift"),
        )
    status = resp.get("status")
    if status is not None and status not in (200, "200"):
        raise RuntimeError(f"{action} status={status} message={resp.get('message') or ''}")
    code = resp.get("code")
    if code is not None and code not in (0, "0"):
        raise RuntimeError(f"{action} code={code} message={resp.get('message') or ''}")
    if "data" not in resp or not isinstance(resp.get("data"), dict):
        raise ProtocolDriftError(
            f"{action} protocol_drift: missing or non-dict 'data' payload",
            drive_type=drive_type,
            channel=channel,
            reason="missing_data_dict",
        )
    data = resp["data"]
    if "list" not in data or not isinstance(data.get("list"), list):
        raise ProtocolDriftError(
            f"{action} protocol_drift: missing or non-list 'data.list' payload",
            drive_type=drive_type,
            channel=channel,
            reason="missing_list_payload",
        )
    from .completeness import require_complete, valid_normalization
    require_complete(resp, drive_type=drive_type, channel=channel)
    items = data["list"]
    if not items:
        return []
    if any(not isinstance(item, dict) for item in items):
        raise ProtocolDriftError(
            f"{action} protocol_drift: non-dict item found in 'data.list'",
            drive_type=drive_type,
            channel=channel,
            reason="item_schema_drift",
        )
    normalized = normalize_lsdir_items("/", items)
    if not valid_normalization(items, normalized, has_valid_listing_item_keys):
        raise ProtocolDriftError(
            f"{action} protocol_drift: invalid or duplicate fid/name in {len(items)} items",
            drive_type=drive_type,
            channel=channel,
            reason="item_schema_drift",
        )
    return list(items)


def count_existing_dir_cache_entries(
    db: Session,
    *,
    account_id: int,
    parent_fid: str,
    parent_path: str,
    limit: int | None = None,
) -> int:
    """统计指定目录当前在 lsdir_cache 中的存量条目数（传入 limit 时走有界 LIMIT 探测，避免写事务内全子树 COUNT(*)）。"""
    norm_path = _normalize_parent_path(parent_path)
    pfid = str(parent_fid or "").strip()
    lim = int(limit) if limit is not None and int(limit) > 0 else None
    if norm_path == "/":
        if lim is not None:
            rows = db.execute(
                select(DriveAccountLsdirCache.id)
                .where(DriveAccountLsdirCache.account_id == int(account_id))
                .limit(lim)
            ).all()
            return len(rows)
        cnt = db.execute(
            select(func.count())
            .select_from(DriveAccountLsdirCache)
            .where(DriveAccountLsdirCache.account_id == int(account_id))
        ).scalar()
        return int(cnt or 0)

    escaped_prefix = f"{_escape_like(norm_path)}/%"
    conds = [DriveAccountLsdirCache.full_path.like(escaped_prefix, escape="\\")]
    if pfid:
        conds.append(DriveAccountLsdirCache.parent_fid == pfid)
    if lim is not None:
        rows = db.execute(
            select(DriveAccountLsdirCache.id)
            .where(
                DriveAccountLsdirCache.account_id == int(account_id),
                or_(*conds),
            )
            .limit(lim)
        ).all()
        return len(rows)
    cnt = db.execute(
        select(func.count())
        .select_from(DriveAccountLsdirCache)
        .where(
            DriveAccountLsdirCache.account_id == int(account_id),
            or_(*conds),
        )
    ).scalar()
    return int(cnt or 0)


def is_cliff_drop_exempt_path(
    db: Session | None,
    *,
    account_id: int,
    parent_path: str,
) -> bool:
    """判定目录是否属于动态暂存/转存目录（监控整理迁出后归零属正常状态，豁免断崖冻结与协议改版误报）。"""
    from app.services.dl302_strm import is_staging_path

    norm_path = _normalize_parent_path(parent_path)
    if not norm_path or norm_path == "/":
        return False
    staging = is_staging_path(norm_path)
    if db is None or int(account_id or 0) <= 0:
        return staging
    try:
        from app.models.drive_account import DriveAccount
        from app.services.drive_accounts import resolve_drive_account_config

        acc = db.get(DriveAccount, int(account_id))
        if acc is None:
            return staging
        cfg = resolve_drive_account_config(acc)
        if not isinstance(cfg, dict):
            return False
        media = str(cfg.get("default_library_root") or cfg.get("default_media_dir") or "").strip()
        if media:
            media = _normalize_parent_path(media)
            if media == "/" or norm_path == media or norm_path.startswith(media + "/") or media.startswith(norm_path + "/"):
                return False
        transfer = _normalize_parent_path(str(cfg.get("default_transfer_dir") or "").strip())
        return staging or bool(transfer and transfer != "/" and (
            norm_path == transfer or norm_path.startswith(transfer + "/")))
    except Exception as exc:
        logger.debug("is_cliff_drop_exempt_path check skipped account_id=%s path=%s err=%s", account_id, norm_path, scrub_sensitive_text(str(exc)))
        return False


def should_freeze_cliff_drop(
    db: Session,
    *,
    account_id: int,
    parent_fid: str,
    parent_path: str,
    incoming_count: int,
    force_empty_overwrite: bool = False,
    min_existing: int = CLIFF_DROP_MIN_EXISTING_ITEMS,
) -> tuple[bool, int]:
    """Freeze unexpected empty directories and severe partial drops. Manual bypass is empty-only."""
    incoming = int(incoming_count or 0)
    if is_cliff_drop_exempt_path(db, account_id=account_id, parent_path=parent_path):
        return False, 0
    # A partial listing losing >=90% is guarded (100→10, but not 100→11).
    # Even 1→0 freezes. Only a confirmed empty deletion may use force_empty_overwrite.
    if incoming:
        from .completeness import partial_drop
        return partial_drop(db, int(account_id), parent_fid, incoming, max(1, min_existing), parent_path)
    if force_empty_overwrite is True:
        return False, 0
    eff_min = max(1, int(min_existing or CLIFF_DROP_MIN_EXISTING_ITEMS))
    existing = count_existing_dir_cache_entries(
        db,
        account_id=int(account_id),
        parent_fid=str(parent_fid or ""),
        parent_path=parent_path,
        limit=eff_min,
    )
    if existing > 0:
        return True, existing
    return False, existing


def record_and_alert_protocol_drift(
    *,
    account_key: str,
    drive_type: str,
    channel: str = "web",
    account_name: str = "",
    path: str = "",
    reason: str = "",
    cooldown_sec: float = 300.0,
    alert_window_sec: float = 21600.0,
) -> bool:
    """记录协议漂移/归零断崖并在 (drive_type, channel) 6–12h 窗口内合并发送 1 次异步告警。"""
    dt = str(drive_type or "unknown").strip().lower() or "unknown"
    ch = str(channel or "web").strip().lower() or "web"
    should_alert = account_health_gatekeeper.record_protocol_drift(
        account_key,
        drive_type=dt,
        channel=ch,
        cooldown_sec=cooldown_sec,
        reason=reason,
        alert_window_sec=alert_window_sec,
    )
    if not should_alert:
        return False

    openapi_tip = (
        f"\n建议：[{dt}] 支持官方 OpenAPI 通道，如当前为 Web 通道可优先改用 OpenAPI 凭据以降低接口改版影响。"
        if ch == "web" and dt in _OPENAPI_CAPABLE_DRIVES
        else ""
    )
    safe_reason = scrub_sensitive_text(str(reason or "protocol_drift"), max_len=300) or "protocol_drift"
    title = f"[cloudautostrm] 疑似网盘协议改版/断崖保护：{dt} ({ch})"
    content = (
        f"网盘类型：{dt}（通道：{ch}）\n"
        f"触发账号：{account_name or account_key or '-'}\n"
        f"受影响目录：{path or '/'}\n"
        f"异常原因：{safe_reason}\n"
        "已自动触发保护：冻结本次缓存清空并禁删本地 .strm 孤儿，避免误清空媒体库。\n"
        "排查建议：前往「网盘账号」点击该账号的「协议诊断」导出脱敏快照以便快速定位。"
        f"{openapi_tip}"
    )
    try:
        from app.services.notifications.sender import send_runtime_async

        send_runtime_async(
            scrub_sensitive_text(title),
            scrub_sensitive_text(content, max_len=1200),
            event_key=f"protocol_drift:{dt}:{ch}",
            bypass_quiet_hours=False,
            job_name=f"协议漂移告警:{dt}/{ch}",
        )
    except Exception as exc:
        logger.warning("send protocol_drift alert failed drive=%s channel=%s err=%s", dt, ch, exc)
    return True
