"""播种前空间/单文件体积预检与 115 每日开分享软上限护栏（纯壳层共享模块，零核心导入）。

职责：
1. 跨盘 CAS 秒传与同盘子号播种共用的目标账号预检：
   - 单文件体积上限（`seed_max_file_size_gb`，可选，留空不限）；
   - 目标剩余空间预检（含 `1.2x` 安全余量与账号级最小预留 `seed_min_free_gb` / 全局 `CAS_RESERVE_GB`，
     并支持批量任务内累加扣除已消费字节 `consumed_bytes`；缺失容量画像时 Fail-Open 放行）。
2. 115 账号（按物理 UID 聚合 + 北京时间自然日）每日开分享软上限：
   - 全局默认 `DL302Setting.config_kv["Cloud115DailyShareLimit"]`（默认 `60`，`0` = 不限）；
   - 支持单账号 `config_json["daily_share_limit"]` 覆写（`None` 继承全局，`0` 不限，`1..2000` 自定义）；
   - 基于 `playback_temp_shares` 持久化计数，在发起远端建链前拦截，绝不污染分享冷却与播放健康分。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
import time
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from app.core.cloud115_identity import extract_115_uid
from app.core.routing_identity import min_positive
from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.routing_v2 import PlaybackTempShare as Share
from app.services.community_rules_bundle import get_drive_risk_hint
from app.services.runtime_config_cache import RuntimeConfigCache

logger = logging.getLogger(__name__)

SHARE_RESTRICTED_COOLDOWN_SEC = 3600
DEFAULT_CLOUD115_DAILY_SHARE_LIMIT = 60
MAX_CLOUD115_DAILY_SHARE_LIMIT = 2000
MAX_SEED_FILE_SIZE_GB = 10000
MAX_SEED_MIN_FREE_GB = 100000
DEFAULT_SEED_HEADROOM_RATIO = 1.2
DEFAULT_CAS_RESERVE_GB = 1.0
DL302_CLOUD115_DAILY_SHARE_LIMIT_KEY = "Cloud115DailyShareLimit"

COUNTED_TEMP_SHARE_STATES = (
    "creating",
    "active",
    "pending_revoke",
    "revoking",
    "revoked",
    "manual_review",
)

try:
    from zoneinfo import ZoneInfo

    _SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except Exception as exc:
    logger.debug("ZoneInfo(Asia/Shanghai) unavailable, fallback UTC+8: %s", exc)
    _SHANGHAI_TZ = timezone(timedelta(hours=8))

_GIB = 1024 ** 3


def _is_restriction_error_text(text: str) -> bool:
    return any(marker in (text or "") for marker in (
        "4200040", "限制分享", "禁止分享", "封禁分享", "分享功能受限", "分享受限",
    ))


def share_restriction_age(row, now: float) -> float | None:
    if row is None or row.state != "failed" or not row.created_at or not _is_restriction_error_text(row.last_error):
        return None
    created = row.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max(0.0, now - created.timestamp())


def share_scopes(db, account_ids):
    """Resolve all aliases with one lookup, including siblings outside the requested page."""
    scopes = {aid: f"acct:{aid}" for aid in account_ids}
    if db is not None:
        _, uids, groups = _load_115_uid_groups(db)
        for uid in {uids.get(aid) for aid in account_ids} - {None, ""}:
            scopes.update({aid: f"115:{uid}" for aid in groups[uid]})
    return scopes


def _valid_clear(key, value, now):
    if not key.startswith(("115:", "acct:")) or not isinstance(value, dict):
        return None
    at = value.get("cleared_after_unix")
    if type(at) in (int, float) and now - 86400 < at <= now:
        return {"cleared_after_unix": at}


_SHARE_CLEARS = RuntimeConfigCache("share_restriction_clears_v1", 200, _valid_clear)


def clear_share_restriction(db, key):
    _SHARE_CLEARS.update_in_session(db, {key: {"cleared_after_unix": time.time()}})


def share_events(db, scopes, now):
    """A later successful creation ends enforcement but retains the historical warning."""
    failures, successes = {}, set()
    clears = _SHARE_CLEARS.read_current(db) if db is not None else {}
    if db is not None:
        start = datetime.fromtimestamp(now - 86400, timezone.utc).replace(tzinfo=None)
        stmt = select(Share.master_account_id, Share.state, Share.last_error, Share.created_at).where(
            Share.master_account_id.in_(list(scopes)), Share.created_at > start,
            Share.state.in_(("failed", "active", "revoked", "pending_revoke", "revoking"))
        ).order_by(Share.created_at.desc(), Share.id.desc())
        for row in db.execute(stmt):
            key = scopes[row.master_account_id]
            if key in clears and row.created_at.replace(tzinfo=timezone.utc).timestamp() <= clears[key]["cleared_after_unix"]:
                continue
            if key in failures:
                continue
            if row.state != "failed":
                successes.add(key)
            elif (age := share_restriction_age(row, now)) is not None and age < 86400:
                remaining = 0 if key in successes else max(0, math.ceil(SHARE_RESTRICTED_COOLDOWN_SEC - age))
                failures[key] = remaining, scrub_sensitive_text(row.last_error, max_len=160), now - age
    return failures, successes, clears


def account_share_restrictions(db: Session | None, account_ids: list[int], *, scopes=None) -> dict[int, dict[str, Any]]:
    from app.services import core_client

    if not account_ids:
        return {}
    now = time.time()
    scopes = scopes or share_scopes(db, account_ids)
    failures, _, clears = share_events(db, scopes, now)
    result = {}
    for aid in account_ids:
        runtime = core_client.get_account_share_runtime_status(aid)
        clear = clears.get(scopes[aid])
        if clear and runtime.get("restricted_at_unix", 0) <= clear["cleared_after_unix"]:
            runtime = {}
        remaining, reason, _ = failures.get(scopes[aid], (0, "", 0))
        remaining = max(remaining, int(runtime.get("share_cooldown_remaining_sec") or 0))
        active = remaining > 0 or bool(runtime.get("share_restricted"))
        result[aid] = {
            "share_restricted": active,
            "share_recently_restricted": active or scopes[aid] in failures,
            "share_restricted_reason": scrub_sensitive_text(runtime.get("share_restricted_reason") or reason, max_len=160),
            "share_cooldown_remaining_sec": remaining,
            "share_restricted_until_unix": int(now) + remaining if remaining else 0,
        }
    return result


def capacity_unknown(profile_json):
    profile = capacity_profile(profile_json)
    return not _total_space_bytes(profile) and not _available_space_bytes(profile, None)


def shares_family_fid(drive_type: str, master_cfg: dict, sub_cfg: dict) -> bool:
    if drive_type != "cloud189":
        return False
    from app.services.drive_account_roles import can_share_189_family_fid

    def meta(cfg):
        return SimpleNamespace(drive_type=drive_type, storage_space=cfg.get("storage_space"),
                               family_id=cfg.get("family_id"))

    return can_share_189_family_fid(meta(master_cfg), meta(sub_cfg))


def _fmt_gb(num_bytes: int) -> str:
    val = max(0, int(num_bytes or 0))
    if val >= _GIB:
        return f"{val / _GIB:.2f} GB"
    if val >= 1024 ** 2:
        return f"{val / (1024 ** 2):.1f} MB"
    return f"{val} B"


def _parse_optional_int(raw: Any, *, lo: int, hi: int) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        iv = int(text)
    except (TypeError, ValueError, OverflowError) as exc:
        logger.debug("seeding_guardrails ignore invalid int=%r err=%s", raw, exc)
        return None
    if iv < lo:
        return None
    return min(hi, iv)


def extract_account_seeding_guard_fields(cfg: dict[str, Any] | None) -> dict[str, int | None]:
    """提取单账号播种护栏配置（均存储在 DriveAccount.config_json，零迁移）。"""
    d = cfg if isinstance(cfg, dict) else {}
    return {
        "seed_max_file_size_gb": _parse_optional_int(d.get("seed_max_file_size_gb"), lo=1, hi=MAX_SEED_FILE_SIZE_GB),
        "seed_min_free_gb": _parse_optional_int(d.get("seed_min_free_gb"), lo=1, hi=MAX_SEED_MIN_FREE_GB),
        "daily_share_limit": _parse_optional_int(d.get("daily_share_limit"), lo=0, hi=MAX_CLOUD115_DAILY_SHARE_LIMIT),
    }


def capacity_profile(profile_json: str | dict[str, Any] | None) -> dict[str, Any]:
    if not profile_json:
        return {}
    if isinstance(profile_json, dict):
        return profile_json
    try:
        profile = json.loads(profile_json)
    except (ValueError, TypeError) as exc:
        logger.debug("parse profile_json failed: %s", exc)
        return {}
    return profile if isinstance(profile, dict) else {}


def _total_space_bytes(profile: dict[str, Any]) -> int | None:
    raw = profile.get("raw")
    candidates = [profile.get("total_space")]
    if isinstance(raw, dict):
        for key in ("account_info", "member_info"):
            info = raw.get(key)
            if isinstance(info, dict):
                candidates.append(info.get("size_total_raw"))
    for value in candidates:
        if value is None or isinstance(value, bool):
            continue
        try:
            total = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("parse profile capacity failed: %s", exc)
            continue
        if total > 0:
            return total
    return None


def extract_available_space_bytes_from_profile_json(profile_json: str | dict[str, Any] | None) -> int | None:
    prof = capacity_profile(profile_json)
    return _available_space_bytes(prof, _total_space_bytes(prof))


def _available_space_bytes(prof: dict[str, Any], total_val: int | None) -> int | None:
    for key in ("available_space", "free_space", "available_bytes", "free_bytes", "remaining_space"):
        v = prof.get(key)
        if v is not None and not isinstance(v, bool):
            try:
                val = int(v)
                if val > 0:
                    return val
                if val == 0 and total_val is not None and total_val > 0:
                    return 0
            except (TypeError, ValueError, OverflowError) as exc:
                logger.debug("parse profile_json field %s failed: %s", key, exc)
    raw_used = prof.get("used_space")
    if total_val is not None and total_val > 0 and raw_used is not None and not isinstance(raw_used, bool):
        try:
            used_val = int(raw_used)
            if used_val >= 0:
                return max(0, total_val - used_val)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.debug("parse profile_json total/used failed: %s", exc)
            return None
    return None


def resolve_default_reserve_gb(override: float | None = None) -> float:
    if override is not None:
        return max(0.0, float(override))
    raw = str(os.getenv("CAS_RESERVE_GB", "") or "").strip()
    if raw:
        try:
            value = float(raw)
            if math.isfinite(value * _GIB):
                return max(0.0, value)
        except ValueError as exc:
            logger.debug("parse CAS_RESERVE_GB=%r failed: %s", raw, exc)
    return DEFAULT_CAS_RESERVE_GB


def check_seeding_target_preflight(
    profile_json: str | dict[str, Any] | None,
    file_size: int,
    *,
    account_config: dict[str, Any] | None = None,
    reserve_gb: float | None = None,
    consumed_bytes: int = 0,
    headroom_ratio: float = DEFAULT_SEED_HEADROOM_RATIO,
) -> tuple[bool, str, str]:
    """播种前目标账号预检：返回 `(allowed, code, human_reason)`。

    1. 若账号配置了 `seed_max_file_size_gb > 0` 且文件体积超限，直接拦截（即使缺失容量画像也生效）；
    2. 若目标账号有容量画像，则校验 `可用空间 - 已累积消费 >= max(ceil(size * 1.2), size + 预留空间)`；
       缺失容量画像时 Fail-Open 放行。
    """
    size = max(0, int(file_size or 0))
    fields = extract_account_seeding_guard_fields(account_config)
    max_file_gb = fields["seed_max_file_size_gb"]
    if max_file_gb is not None and size > max_file_gb * _GIB:
        return (
            False,
            "seed_file_size_exceeds_limit",
            f"单文件体积 {_fmt_gb(size)} 超过目标账号播种上限 {max_file_gb} GB，已跳过",
        )

    profile = capacity_profile(profile_json)
    total_space = _total_space_bytes(profile)
    if total_space and size > total_space:
        return (
            False,
            "seed_target_capacity_too_small",
            f"目标子号总容量 {_fmt_gb(total_space)} 小于文件体积 {_fmt_gb(size)}，无法播种",
        )
    avail = _available_space_bytes(profile, total_space)
    if avail is None:
        return True, "", ""

    eff_avail = max(0, avail - max(0, int(consumed_bytes or 0)))
    if reserve_gb is not None:
        eff_reserve_gb = max(0.0, float(reserve_gb))
    elif fields["seed_min_free_gb"] is not None:
        eff_reserve_gb = float(fields["seed_min_free_gb"])
    else:
        eff_reserve_gb = resolve_default_reserve_gb(None)
    reserve_bytes = int(eff_reserve_gb * _GIB)
    ratio = max(1.0, float(headroom_ratio or 1.0))
    needed = max(math.ceil(size * ratio), size + reserve_bytes) if size > 0 else reserve_bytes
    if eff_avail < needed:
        return (
            False,
            "seed_target_space_insufficient",
            f"目标账号可用空间不足（剩余 {_fmt_gb(eff_avail)} < 需要 {_fmt_gb(needed)}，含安全预留），已跳过播种",
        )
    return True, "", ""


def shanghai_day_start_utc_naive(now_ts: float | None = None) -> datetime:
    """计算北京时间（Asia/Shanghai）当日 00:00:00 对应的 UTC naive 时间戳。"""
    ts = time.time() if now_ts is None else float(now_ts)
    local_dt = datetime.fromtimestamp(ts, tz=_SHANGHAI_TZ)
    day_start = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return day_start.astimezone(timezone.utc).replace(tzinfo=None)


def get_default_cloud115_daily_share_limit() -> int:
    limit = get_drive_risk_hint("115", "daily_share_limit", DEFAULT_CLOUD115_DAILY_SHARE_LIMIT)
    return max(1, min(500, limit))


def parse_global_115_daily_share_limit(kv_map: dict[str, str] | None) -> int:
    raw = (kv_map or {}).get(DL302_CLOUD115_DAILY_SHARE_LIMIT_KEY)
    parsed = _parse_optional_int(raw, lo=0, hi=MAX_CLOUD115_DAILY_SHARE_LIMIT)
    return get_default_cloud115_daily_share_limit() if parsed is None else parsed


def _load_global_115_daily_share_limit(db: Session) -> int:
    from app.services.dl302_settings import parse_dl302_config_kv

    row = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    if row is None or not str(row.config_kv or "").strip():
        return get_default_cloud115_daily_share_limit()
    return parse_global_115_daily_share_limit(parse_dl302_config_kv(row.config_kv))


def _load_115_uid_groups(db: Session) -> tuple[dict[int, dict[str, Any]], dict[int, str], dict[str, list[int]]]:
    rows = db.scalars(
        select(DriveAccount)
        .where(DriveAccount.drive_type == "115")
        .options(load_only(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type, DriveAccount.cookie, DriveAccount.config_json))
    ).all()
    cfgs: dict[int, dict[str, Any]] = {}
    uid_by_id: dict[int, str] = {}
    ids_by_uid: dict[str, list[int]] = {}
    for acc in rows:
        aid = int(acc.id)
        cfg = AdapterRegistry.parse_config_json("115", acc.config_json, acc.cookie)
        cfg_d = cfg if isinstance(cfg, dict) else {}
        uid = extract_115_uid(acc.cookie, cfg_d)
        cfgs[aid] = cfg_d
        uid_by_id[aid] = uid
        if uid:
            ids_by_uid.setdefault(uid, []).append(aid)
    return cfgs, uid_by_id, ids_by_uid


def _daily_share_counts(account_ids, now_ts):
    start = shanghai_day_start_utc_naive(now_ts)
    return select(Share.master_account_id, func.count(Share.id)).where(
        Share.drive_type == "115",
        Share.master_account_id.in_(account_ids),
        Share.state.in_(COUNTED_TEMP_SHARE_STATES),
        Share.created_at >= start,
        Share.created_at < start + timedelta(days=1),
    ).group_by(Share.master_account_id)


def count_115_daily_shares(db: Session, account_ids: list[int], *, now_ts: float | None = None) -> int:
    if not account_ids:
        return 0
    return sum(count for _, count in db.execute(_daily_share_counts(account_ids, now_ts)))


def _group_share_limit(cfgs, peers, default):
    # Resolve inheritance per account before taking the strictest nonzero limit.
    limits = (extract_account_seeding_guard_fields(cfgs.get(aid))["daily_share_limit"] for aid in peers)
    return min_positive(*(default if limit is None else limit for limit in limits))


def check_115_daily_share_budget(
    db: Session,
    account_id: int,
    *,
    now_ts: float | None = None,
    global_limit: int | None = None,
) -> tuple[bool, int, int, str]:
    """校验 115 账号当日（北京时间自然日、按物理 UID 聚合）开分享软上限。

    返回 `(allowed, used, effective_limit, reason)`；`effective_limit == 0` 表示不限制。
    """
    aid = int(account_id or 0)
    if aid <= 0:
        return True, 0, 0, ""
    cfgs, uid_by_id, ids_by_uid = _load_115_uid_groups(db)
    uid = uid_by_id.get(aid, "")
    peer_ids = ids_by_uid.get(uid, [aid])
    default = (_load_global_115_daily_share_limit(db) if global_limit is None
               else max(0, min(MAX_CLOUD115_DAILY_SHARE_LIMIT, int(global_limit))))
    eff_limit = _group_share_limit(cfgs, peer_ids, default)
    used = count_115_daily_shares(db, peer_ids, now_ts=now_ts)
    if eff_limit and used >= eff_limit:
        return False, used, eff_limit, f"daily_share_budget_exceeded:115:{used}/{eff_limit}"
    return True, used, eff_limit, ""


def snapshot_115_daily_share_usage(
    db: Session,
    parsed_accounts: list[tuple[DriveAccount, dict[str, Any]]],
    *,
    global_limit: int | None = None,
    now_ts: float | None = None,
) -> dict[int, dict[str, int]]:
    """一次性聚合全部 115 账号当日开分享使用量（单条 SQL，零 N+1），供工作台展示。"""
    acc_115 = [(acc, cfg) for acc, cfg in parsed_accounts if str(acc.drive_type or "").strip().lower() == "115"]
    if not acc_115:
        return {}
    # A filtered page may omit the alias imposing the cap or consuming it.
    cfgs, uid_by_id, groups = _load_115_uid_groups(db)
    raw_counts = dict(db.execute(_daily_share_counts(list(cfgs), now_ts)).all())
    out: dict[int, dict[str, int]] = {}
    eff_global = (_load_global_115_daily_share_limit(db) if global_limit is None
                  else max(0, min(MAX_CLOUD115_DAILY_SHARE_LIMIT, int(global_limit))))
    totals = {}
    for acc, _ in acc_115:
        aid = int(acc.id)
        uid = uid_by_id.get(aid, "")
        peers = groups.get(uid, [aid])
        if peers[0] not in totals:
            totals[peers[0]] = (sum(raw_counts.get(i, 0) for i in peers), _group_share_limit(cfgs, peers, eff_global))
        used, eff_limit = totals[peers[0]]
        out[aid] = {"daily_share_used": used, "effective_daily_share_limit": eff_limit}
    return out
