"""v3.3.1 WP-D + v3.5.0 门①/门②: 追剧频道内容信誉（仅异剧/空包/虚标扣分 + 转发去重 + 独立到期复验 + 28KB 裁剪）。"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.config_store import read_config_raw, write_config_raw
from app.models.drive_account import DriveAccount
from app.services.drama_share_expiry import classify_share_failure

logger = logging.getLogger(__name__)

REPUTATION_CONFIG_KEY = "drama_source_reputation"
REPUTATION_SCHEMA_VERSION = 2
MAX_CHANNELS = 128
MAX_CHANNEL_KEY_CHARS = 48
MAX_CHANNEL_KEY_BYTES = 96
MAX_JSON_BYTES = 28_000
MAX_SEEN_BAD_PER_CHANNEL = 8
COOLDOWN_BASE_SECONDS = 3600
COOLDOWN_MAX_SECONDS = 86_400
HALF_OPEN_TOP_N = 3


def normalize_channel_key(raw: Any) -> str:
    """规范化频道键：去空白、限长 <= 48 字符且 UTF-8 <= 96 字节。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = text[:MAX_CHANNEL_KEY_CHARS]
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_CHANNEL_KEY_BYTES:
        text = encoded[:MAX_CHANNEL_KEY_BYTES].decode("utf-8", errors="ignore").strip()
    return text


def extract_channel_key(item: dict[str, Any] | None) -> str:
    """从搜索候选条目提取稳定频道标识 `source:channel`（缺失 channel 时回退 `source`）。"""
    if not isinstance(item, dict):
        return ""
    src = str(item.get("source_key") or item.get("source") or "").strip().lower()
    ch = str(item.get("channel") or item.get("channel_name") or "").strip()
    if src and ch:
        return normalize_channel_key(f"{src}:{ch}")
    if ch:
        return normalize_channel_key(ch)
    return normalize_channel_key(src)


def _short_evidence_digest(share_key_id: str | None) -> str:
    raw = str(share_key_id or "").strip().lower()
    if not raw:
        return ""
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def is_content_defect(reason: str | None) -> bool:
    """门①：内容信誉仅针对核验出的「异剧 / 空包 / 虚标」；正常 404/取消分享/代理404/限流/超时/未解析标题绝不扣分。"""
    return classify_share_failure(reason).is_content_defect


def is_deterministic_source_defect(reason: str | None) -> bool:
    """兼容别名：与门①内容信誉口径严格对齐（仅核验出的内容缺陷返回 True）。"""
    return is_content_defect(reason)


def _int_val(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default


def _clean_seen_bad(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        tok = str(item or "").strip()[:12]
        if tok and tok not in out:
            out.append(tok)
    return out[-MAX_SEEN_BAD_PER_CHANNEL:]


def _json_byte_len(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def sanitize_reputation_payload(raw: Any) -> dict[str, Any]:
    """清洗并裁剪频道信用分载荷：<=128 频道、key<=48字/96B、UTF-8 JSON <= 28,000B。

    门① 升级不继承历史「取消分享」惩罚：旧版 version<2 载荷升级至 version=2 时，
    旧 `fail` 降级为 `avail_fail`（仅作同档次要排序），`fail`/`consec`/`cd_until` 清零。
    """
    raw_channels = raw.get("channels") if isinstance(raw, dict) else None
    if not isinstance(raw_channels, dict):
        return {"version": REPUTATION_SCHEMA_VERSION, "channels": {}}

    raw_version = _int_val(raw.get("version"), default=1)
    is_legacy_v1 = raw_version < REPUTATION_SCHEMA_VERSION

    cleaned: dict[str, dict[str, Any]] = {}
    for k, entry in raw_channels.items():
        ck = normalize_channel_key(k)
        if not ck or not isinstance(entry, dict):
            continue
        legacy_fail = _int_val(entry.get("fail", entry.get("fail_count", 0)))
        if is_legacy_v1:
            cleaned[ck] = {
                "hit": _int_val(entry.get("hit", entry.get("hit_count", 0))),
                "fail": 0,
                "avail_fail": _int_val(entry.get("avail_fail", 0)) + legacy_fail,
                "consec": 0,
                "cd_until": 0,
                "last_reprobe": 0,
                "last_hit": _int_val(entry.get("last_hit", entry.get("last_hit_at", 0))),
                "ts": _int_val(entry.get("ts", entry.get("updated_at", 0))),
            }
        else:
            rec: dict[str, Any] = {
                "hit": _int_val(entry.get("hit", entry.get("hit_count", 0))),
                "fail": legacy_fail,
                "avail_fail": _int_val(entry.get("avail_fail", 0)),
                "consec": _int_val(entry.get("consec", entry.get("consecutive_fails", 0))),
                "cd_until": _int_val(entry.get("cd_until", entry.get("cooldown_until", 0))),
                "last_reprobe": _int_val(entry.get("last_reprobe", 0)),
                "last_hit": _int_val(entry.get("last_hit", entry.get("last_hit_at", 0))),
                "ts": _int_val(entry.get("ts", entry.get("updated_at", 0))),
            }
            seen_bad = _clean_seen_bad(entry.get("seen_bad"))
            if seen_bad:
                rec["seen_bad"] = seen_bad
            seen_avail = _clean_seen_bad(entry.get("seen_avail"))
            if seen_avail:
                rec["seen_avail"] = seen_avail
            cleaned[ck] = rec

    if len(cleaned) > MAX_CHANNELS:
        ordered_keys = sorted(
            cleaned.keys(),
            key=lambda key: (cleaned[key]["ts"], cleaned[key]["last_hit"], cleaned[key]["hit"]),
        )
        for drop_k in ordered_keys[: len(cleaned) - MAX_CHANNELS]:
            cleaned.pop(drop_k, None)

    out: dict[str, Any] = {"version": REPUTATION_SCHEMA_VERSION, "channels": cleaned}
    if _json_byte_len(out) > MAX_JSON_BYTES:
        # 先裁 seen_bad/seen_avail 辅助数组，再按 LRU 淘汰最老频道
        for rec in cleaned.values():
            rec.pop("seen_bad", None)
            rec.pop("seen_avail", None)
        if _json_byte_len(out) > MAX_JSON_BYTES:
            lru_keys = sorted(
                cleaned.keys(),
                key=lambda key: (cleaned[key]["ts"], cleaned[key]["last_hit"], cleaned[key]["hit"]),
            )
            for drop_k in lru_keys:
                if _json_byte_len(out) <= MAX_JSON_BYTES:
                    break
                cleaned.pop(drop_k, None)
    return out


def load_reputation(db: Session) -> dict[str, Any]:
    raw = read_config_raw(db, REPUTATION_CONFIG_KEY)
    return sanitize_reputation_payload(raw)


def save_reputation(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    clean = sanitize_reputation_payload(payload)
    write_config_raw(db, REPUTATION_CONFIG_KEY, clean)
    return clean


def record_channel_outcome(
    db: Session,
    *,
    channel_key: str,
    success: bool,
    reason: str = "",
    share_key_id: str | None = None,
    now_ts: int | None = None,
    short_lived_penalty: int = 0,
    revoke_hit: bool = False,
) -> bool:
    """门① 记录单频道校验结果：
    - 代理404/单账号权限/限流/超时/来源故障：严禁写库、严禁扣分；
    - 正常分享 404/取消分享：仅记次要可用率 `avail_fail`（按转发链去重），严禁扣内容信誉或触发冷却；
    - 核验出的内容缺陷（异剧/空包/虚标）：按转发链去重只算 1 次独立证据，连续 >=2 次才进入内容冷却。
    """
    ck = normalize_channel_key(channel_key)
    if not ck:
        return False

    now = int(now_ts if now_ts is not None else time.time())
    digest = _short_evidence_digest(share_key_id)

    if not success:
        attr = classify_share_failure(reason)
        if attr.is_transient:
            return False
        if not attr.is_content_defect and not attr.is_confirmed_share_invalid:
            return False

        payload = load_reputation(db)
        channels: dict[str, dict[str, Any]] = payload["channels"]
        entry = dict(
            channels.get(ck)
            or {"hit": 0, "fail": 0, "avail_fail": 0, "consec": 0, "cd_until": 0, "last_reprobe": 0, "last_hit": 0, "ts": 0}
        )
        if attr.is_confirmed_share_invalid:
            # 正常 404/取消分享：只记次要可用率，不扣内容信誉、不进冷却、不撤 hit
            seen_avail = list(entry.get("seen_avail") or [])
            if digest and digest in seen_avail:
                return False
            if digest:
                seen_avail.append(digest)
                entry["seen_avail"] = seen_avail[-MAX_SEEN_BAD_PER_CHANNEL:]
            entry["avail_fail"] = int(entry.get("avail_fail", 0)) + 1
            entry["ts"] = now
            channels[ck] = entry
            save_reputation(db, payload)
            return True

        # 核验出的内容缺陷（异剧/空包/虚标）：同一条转发链只算 1 次独立证据
        seen_bad = list(entry.get("seen_bad") or [])
        if digest and digest in seen_bad:
            return False
        if digest:
            seen_bad.append(digest)
            entry["seen_bad"] = seen_bad[-MAX_SEEN_BAD_PER_CHANNEL:]
        if revoke_hit:
            entry["hit"] = max(0, int(entry.get("hit", 0)) - 1)
        entry["fail"] = int(entry.get("fail", 0)) + max(1, int(short_lived_penalty or 1))
        entry["consec"] = int(entry.get("consec", 0)) + 1
        entry["ts"] = now
        if entry["consec"] >= 2:
            backoff = min(COOLDOWN_MAX_SECONDS, COOLDOWN_BASE_SECONDS * (2 ** min(4, entry["consec"] - 2)))
            entry["cd_until"] = now + backoff
        channels[ck] = entry
        save_reputation(db, payload)
        return True

    payload = load_reputation(db)
    channels = payload["channels"]
    entry = dict(
        channels.get(ck)
        or {"hit": 0, "fail": 0, "avail_fail": 0, "consec": 0, "cd_until": 0, "last_reprobe": 0, "last_hit": 0, "ts": 0}
    )
    entry["hit"] = int(entry.get("hit", 0)) + 1
    entry["consec"] = 0
    entry["cd_until"] = 0
    entry["last_reprobe"] = 0
    entry["last_hit"] = now
    entry["ts"] = now
    channels[ck] = entry
    save_reputation(db, payload)
    return True


def record_channel_reprobe(db: Session, *, channel_key: str, now_ts: int | None = None) -> None:
    """记录冷却到期频道消耗 1 次受限复验机会。"""
    ck = normalize_channel_key(channel_key)
    if not ck:
        return
    now = int(now_ts if now_ts is not None else time.time())
    payload = load_reputation(db)
    channels = payload["channels"]
    entry = channels.get(ck)
    if not isinstance(entry, dict):
        return
    entry = dict(entry)
    entry["last_reprobe"] = now
    entry["ts"] = now
    channels[ck] = entry
    save_reputation(db, payload)


def channel_reputation_score(entry: dict[str, Any] | None) -> int:
    """内容信誉主分：仅由有效命中与核验内容缺陷决定（正常 404 不扣内容分）。"""
    if not isinstance(entry, dict):
        return 0
    hits = int(entry.get("hit", 0))
    fails = int(entry.get("fail", 0))
    consec = int(entry.get("consec", 0))
    return min(20, hits * 2) - min(30, fails * 3 + consec * 5)


def availability_tiebreak_score(entry: dict[str, Any] | None) -> int:
    """次要历史可用率微调信号（-2..+2），仅作同档排序参考，绝不触发冷却。"""
    if not isinstance(entry, dict):
        return 0
    hits = int(entry.get("hit", 0))
    avail_fails = int(entry.get("avail_fail", 0))
    total = hits + avail_fails
    if total <= 0:
        return 0
    rate = hits / total
    if rate >= 0.75:
        return 2
    if rate >= 0.5:
        return 1
    if avail_fails >= 3 and rate < 0.25:
        return -2
    if avail_fails >= 2 and rate < 0.5:
        return -1
    return 0


def is_channel_reprobe_eligible(entry: dict[str, Any] | None, *, now_ts: int) -> bool:
    """内容冷却到期即可获得 1 次受限复验，并受 last_reprobe 间隔约束防止每轮无限占预算。"""
    if not isinstance(entry, dict):
        return False
    consec = int(entry.get("consec", 0))
    cd_until = int(entry.get("cd_until", 0))
    if consec < 2 or cd_until <= 0:
        return False
    if cd_until > now_ts:
        return False
    last_reprobe = int(entry.get("last_reprobe", 0))
    if last_reprobe > 0 and last_reprobe >= cd_until and (now_ts - last_reprobe) < COOLDOWN_BASE_SECONDS:
        return False
    return True


def partition_candidates_by_reputation(
    db: Session,
    candidates: list[dict[str, Any]],
    *,
    now_ts: int | None = None,
    reputation_channels: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """将候选分为 `(normal_items, reprobe_items, active_cooldown_items, stats)`。

    冷却到期频道（`consec>=2` 且 `cd_until <= now`）独立进入 `reprobe_items`，
    与是否存在其他频道“健康”候选完全无关。
    """
    if not candidates:
        return [], [], [], {"cooldown_skipped": 0, "reprobe_eligible": 0, "half_open_recovered": 0}
    now = int(now_ts if now_ts is not None else time.time())
    channels = reputation_channels if reputation_channels is not None else (load_reputation(db).get("channels") or {})

    normal: list[tuple[int, int, int, dict[str, Any]]] = []
    reprobe: list[tuple[int, int, int, dict[str, Any]]] = []
    cooled: list[tuple[int, int, int, dict[str, Any]]] = []

    for idx, item in enumerate(candidates):
        ck = extract_channel_key(item)
        entry = channels.get(ck) if ck else None
        score = channel_reputation_score(entry)
        avail = availability_tiebreak_score(entry)
        cd_until = int(entry.get("cd_until", 0)) if isinstance(entry, dict) else 0
        consec = int(entry.get("consec", 0)) if isinstance(entry, dict) else 0
        if cd_until > now:
            cooled.append((cd_until, -score, idx, item))
        elif consec >= 2 and cd_until > 0:
            if is_channel_reprobe_eligible(entry, now_ts=now):
                reprobe.append((cd_until, -avail, idx, item))
            else:
                cooled.append((cd_until, -score, idx, item))
        else:
            normal.append((-score, -avail, idx, item))

    normal.sort(key=lambda t: (t[0], t[1], t[2]))
    reprobe.sort(key=lambda t: (t[0], t[1], t[2]))
    cooled.sort(key=lambda t: (t[1], t[0], t[2]))
    return (
        [t[3] for t in normal],
        [t[3] for t in reprobe],
        [t[3] for t in cooled],
        {
            "cooldown_skipped": len(cooled),
            "reprobe_eligible": len(reprobe),
            "half_open_recovered": 0,
        },
    )


def rank_and_filter_candidates_by_reputation(
    db: Session,
    candidates: list[dict[str, Any]],
    *,
    now_ts: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按频道内容信誉分过滤冷却频道；冷却到期频道独立保留复验位；全冷却时保留 Top 3 半开恢复。"""
    if not candidates:
        return [], {"cooldown_skipped": 0, "reprobe_eligible": 0, "half_open_recovered": 0}
    normal, reprobe, cooled, stats = partition_candidates_by_reputation(db, candidates, now_ts=now_ts)
    if normal or reprobe:
        # 每条冷却到期频道保留至多 1 条复验候选，独立于 normal 是否为空
        seen_reprobe_ch: set[str] = set()
        kept_reprobe: list[dict[str, Any]] = []
        for item in reprobe:
            ck = extract_channel_key(item)
            if ck and ck in seen_reprobe_ch:
                continue
            if ck:
                seen_reprobe_ch.add(ck)
            kept_reprobe.append(item)
        return [*normal, *kept_reprobe], {
            "cooldown_skipped": len(cooled),
            "reprobe_eligible": len(kept_reprobe),
            "half_open_recovered": 0,
        }

    recovered = cooled[:HALF_OPEN_TOP_N]
    return recovered, {
        "cooldown_skipped": max(0, len(cooled) - len(recovered)),
        "reprobe_eligible": 0,
        "half_open_recovered": len(recovered),
    }


def is_sub_player_account(acc: DriveAccount) -> bool:
    from app.services.drama_cross_drive import restricted_role

    return restricted_role(acc)


_is_sub_player_account = is_sub_player_account


def compute_effective_drive_priority_map(
    db: Session,
    task: Any,
    extra: dict[str, Any],
) -> tuple[list[str], dict[str, str], list[str], dict[str, int]]:
    """INV-53: 解析任务多账号优先级；当 task.account_name 与 preferred_accounts 均空时自动继承全局启用账号 priority 排序。"""
    preferred_accounts: list[str] = [
        str(x or "").strip()
        for x in (extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else [])
        if str(x or "").strip()
    ]
    pref_acc_to_drive: dict[str, str] = {}
    ordered_pref_drives: list[str] = []

    if preferred_accounts:
        from app.services.drama_cross_drive import _usable

        acc_rows = db.scalars(select(DriveAccount).where(
            DriveAccount.name.in_(preferred_accounts), DriveAccount.enabled.is_(True),
        ))
        pref_acc_to_drive = {a.name: a.drive_type.strip().lower() for a in acc_rows if _usable(a)}
        preferred_accounts = [name for name in preferred_accounts if name in pref_acc_to_drive]
        for pname in preferred_accounts:
            pdt = pref_acc_to_drive.get(pname, "")
            if pdt and pdt not in ordered_pref_drives:
                ordered_pref_drives.append(pdt)
    elif not str(getattr(task, "account_name", "") or "").strip():
        global_accs = (
            db.execute(
                select(DriveAccount)
                .where(DriveAccount.enabled.is_(True))
                .order_by(
                    DriveAccount.priority.asc(),
                    DriveAccount.is_default.desc(),
                    DriveAccount.id.asc(),
                )
            )
            .scalars()
            .all()
        )
        for acc in global_accs:
            if _is_sub_player_account(acc):
                continue
            aname = str(getattr(acc, "name", "") or "").strip()
            adt = str(getattr(acc, "drive_type", "") or "").strip().lower()
            if not aname or not adt:
                continue
            preferred_accounts.append(aname)
            pref_acc_to_drive[aname] = adt
            if adt not in ordered_pref_drives:
                ordered_pref_drives.append(adt)

    drive_priority_bonus: dict[str, int] = {}
    if ordered_pref_drives:
        total_pd = len(ordered_pref_drives)
        for idx_pd, dt_val in enumerate(ordered_pref_drives):
            drive_priority_bonus[dt_val] = total_pd - idx_pd

    return preferred_accounts, pref_acc_to_drive, ordered_pref_drives, drive_priority_bonus
