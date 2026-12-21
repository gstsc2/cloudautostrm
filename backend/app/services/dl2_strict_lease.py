"""v3.3.0 Stage 2 (INV-330-01): 持久化严格 302 租约服务（两阶段预占/按最终履约提交，绝无 evict_lru 盲踢）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import logging
import threading

from sqlalchemy import case, delete, event, func, select, update
from sqlalchemy.orm import Session

from app.core.playback_contract import normalize_network_identity
from app.models.dl2_strict_lease import Dl2StrictLease

logger = logging.getLogger(__name__)

DEFAULT_STRICT_LEASE_HOLD_SEC = 1800
MIN_STRICT_LEASE_HOLD_SEC = 120
MAX_STRICT_LEASE_HOLD_SEC = 21600
_RESERVE_LOCK = threading.RLock()
# (bind_id, lease_id) -> in-flight reservation refcount for overlapping same-viewer reservations
_RESERVED_REFCOUNTS: dict[tuple[int, int], int] = {}


def _publish_refs(db: Session) -> None:
    staged = db.info.pop("_lease_refs", None)
    if not staged:
        return
    with _RESERVE_LOCK:
        for pending in staged.values():
            for key, count in pending.items():
                if count:
                    _RESERVED_REFCOUNTS[key] = count
                else:
                    _RESERVED_REFCOUNTS.pop(key, None)


def _discard_refs(db: Session, tx: Any) -> None:
    staged = db.info.get("_lease_refs")
    if staged:
        staged.pop(tx, None)


def _stage_refs(db: Session, key: tuple[int, int], count: int) -> None:
    # 当前事务可读取暂存计数，外部仅在最外层提交成功后可见。
    if "_lease_refs_bound" not in db.info:
        db.info["_lease_refs_bound"] = True
        event.listen(db, "after_commit", _publish_refs)
        event.listen(db, "after_transaction_end", _discard_refs)
    staged = db.info.setdefault("_lease_refs", {})
    tx = db.get_nested_transaction() or db.get_transaction() or db.begin()
    staged.setdefault(tx, {})[key] = count


def _refs(db: Session, key: tuple[int, int]) -> int:
    tx = db.get_nested_transaction() or db.get_transaction()
    while tx is not None:
        pending = db.info.get("_lease_refs", {}).get(tx, {})
        if key in pending:
            return pending[key]
        tx = tx.parent
    return _RESERVED_REFCOUNTS.get(key, 1)


def _bind_scope_id(db: Session) -> int:
    get_bind_fn = getattr(db, "get_bind", None)
    bind = get_bind_fn() if callable(get_bind_fn) else None
    eng = getattr(bind, "engine", bind)
    return id(eng) if eng is not None else 0


def _utc_now_naive(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if now.tzinfo is not None:
        return now.astimezone(timezone.utc).replace(tzinfo=None)
    return now


def compute_strict_viewer_key(client_ip: str | None, device_id: str | None = None) -> str:
    """生成严格租约观看者主键：优先按规范网络身份（IPv4 精确 / IPv6 /64），无 IP 时退回设备 ID。"""
    net_id = normalize_network_identity(client_ip)
    if net_id:
        return f"net:{net_id}"[:128]
    dev = str(device_id or "").strip()
    if dev:
        return f"dev:{dev}"[:128]
    return "anon:local"


def hash_lease_path(clean_path: str | None) -> str:
    clean = str(clean_path or "").strip()
    if not clean:
        return ""
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def compute_ip_subnet_prefix(client_ip: str | None, *, ipv4_prefix: int = 24, ipv6_prefix: int = 64) -> str:
    """将客户端 IP 归一为网段前缀（默认 IPv4 /24、IPv6 /64；用于 115 跨区换 IP 冷却与 /16 亲和路由）。"""
    raw = str(client_ip or "").strip()
    if not raw:
        return ""
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(raw)
    except ValueError as exc:
        logger.debug("strict lease ip subnet parse skipped ip=%r err=%s", raw, exc)
        return ""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    plen = ipv4_prefix if ip_obj.version == 4 else ipv6_prefix
    return str(ipaddress.ip_network(f"{ip_obj}/{plen}", strict=False))


def sweep_expired_strict_leases(
    db: Session,
    *,
    account_id: int | None = None,
    now: datetime | None = None,
    retain_cooldown_sec: int = 0,
) -> int:
    """清理已过期或已释放的严格租约行；开启跨 IP 冷却时保留窗口内的历史记录（标记为 expired）用于防跨区瞬移。"""
    now_dt = _utc_now_naive(now)
    retain = max(0, min(86400, int(retain_cooldown_sec or 0)))
    if retain > 0:
        mark_stmt = (
            update(Dl2StrictLease)
            .where(
                Dl2StrictLease.state.in_(("reserved", "active")),
                Dl2StrictLease.lease_hold_until <= now_dt,
            )
            .values(state="expired", updated_at=Dl2StrictLease.updated_at)
        )
        if account_id is not None and int(account_id) > 0:
            mark_stmt = mark_stmt.where(Dl2StrictLease.account_id == int(account_id))
        db.execute(mark_stmt)
        cutoff = now_dt - timedelta(seconds=retain)
        del_stmt = delete(Dl2StrictLease).where(
            Dl2StrictLease.state.in_(("released", "expired")),
            Dl2StrictLease.updated_at <= cutoff,
            Dl2StrictLease.lease_hold_until <= cutoff,
            (Dl2StrictLease.replica_protect_until.is_(None) | (Dl2StrictLease.replica_protect_until <= now_dt)),
        )
        if account_id is not None and int(account_id) > 0:
            del_stmt = del_stmt.where(Dl2StrictLease.account_id == int(account_id))
        res = db.execute(del_stmt)
        return max(0, int(getattr(res, "rowcount", 0) or 0))

    stmt = delete(Dl2StrictLease).where(
        (Dl2StrictLease.replica_protect_until.is_(None) | (Dl2StrictLease.replica_protect_until <= now_dt)),
        (Dl2StrictLease.state.in_(("released", "expired"))) | (Dl2StrictLease.lease_hold_until <= now_dt)
    )
    if account_id is not None and int(account_id) > 0:
        stmt = stmt.where(Dl2StrictLease.account_id == int(account_id))
    res = db.execute(stmt)
    return max(0, int(getattr(res, "rowcount", 0) or 0))


def _check_ip_switch_cooldown(
    db: Session,
    *,
    account_id: int,
    viewer_key: str,
    client_ip: str,
    cooldown_sec: int,
    now_dt: datetime,
) -> bool:
    """检查同账号跨 IP 静默冷却窗：不同 /24（IPv4）或 /64（IPv6）网段在冷却期内禁止切换接入，同网段随时放行。"""
    cd = max(0, min(86400, int(cooldown_sec or 0)))
    if cd <= 0 or not str(client_ip or "").strip():
        return True
    cur_net = compute_ip_subnet_prefix(client_ip, ipv4_prefix=24, ipv6_prefix=64)
    if not cur_net:
        return True
    cutoff = now_dt - timedelta(seconds=cd)
    recent_rows = db.execute(
        select(Dl2StrictLease)
        .where(
            Dl2StrictLease.account_id == int(account_id),
            Dl2StrictLease.viewer_key != viewer_key,
            Dl2StrictLease.state.in_(("reserved", "active", "expired", "released")),
            (Dl2StrictLease.lease_hold_until > cutoff) | (Dl2StrictLease.updated_at > cutoff),
        )
    ).scalars().all()
    for row in recent_rows:
        prev_net = compute_ip_subnet_prefix(row.client_ip, ipv4_prefix=24, ipv6_prefix=64)
        if prev_net and prev_net != cur_net:
            return False
    return True


def get_recent_account_region_subnets(
    db: Session,
    *,
    account_ids: list[int],
    now: datetime | None = None,
    lookback_sec: int = 86400,
) -> dict[int, set[str]]:
    """查询各账号近期服务过的区域网段（IPv4 /16、IPv6 /48），供 115 同区域亲和路由聚拢同省/同运营商观众。"""
    aids = [int(a) for a in account_ids if int(a or 0) > 0]
    if not aids:
        return {}
    now_dt = _utc_now_naive(now)
    cutoff = now_dt - timedelta(seconds=max(300, int(lookback_sec or 86400)))
    rows = db.execute(
        select(Dl2StrictLease.account_id, Dl2StrictLease.client_ip)
        .where(
            Dl2StrictLease.account_id.in_(aids),
            Dl2StrictLease.state.in_(("reserved", "active", "expired", "released")),
            (Dl2StrictLease.lease_hold_until > cutoff) | (Dl2StrictLease.updated_at > cutoff),
        )
    ).all()
    out: dict[int, set[str]] = {}
    for aid, cip in rows:
        reg = compute_ip_subnet_prefix(cip, ipv4_prefix=16, ipv6_prefix=48)
        if reg:
            out.setdefault(int(aid), set()).add(reg)
    return out


def try_reserve_strict_lease(
    db: Session,
    *,
    account_id: int,
    drive_key: str,
    viewer_key: str,
    client_ip: str = "",
    device_id: str = "",
    path_hash: str = "",
    max_concurrent_ips: int = 0,
    hold_sec: int = DEFAULT_STRICT_LEASE_HOLD_SEC,
    ip_switch_cooldown_sec: int = 0,
    now: datetime | None = None,
) -> tuple[bool, int | None, str]:
    """阶段 1（预占）：检查同账号并发活跃观看者及跨区换 IP 冷却窗；超限或冷却期内拒绝新接入，绝不踢出既有活跃播放者。"""
    ok, lid, reason, _newly = try_reserve_strict_lease_ex(
        db,
        account_id=account_id,
        drive_key=drive_key,
        viewer_key=viewer_key,
        client_ip=client_ip,
        device_id=device_id,
        path_hash=path_hash,
        max_concurrent_ips=max_concurrent_ips,
        hold_sec=hold_sec,
        ip_switch_cooldown_sec=ip_switch_cooldown_sec,
        now=now,
    )
    return ok, lid, reason


def try_reserve_strict_lease_ex(
    db: Session,
    *,
    account_id: int,
    drive_key: str,
    viewer_key: str,
    client_ip: str = "",
    device_id: str = "",
    path_hash: str = "",
    max_concurrent_ips: int = 0,
    hold_sec: int = DEFAULT_STRICT_LEASE_HOLD_SEC,
    ip_switch_cooldown_sec: int = 0,
    now: datetime | None = None,
) -> tuple[bool, int | None, str, bool]:
    """扩展版预占：支持单账号独立并发上限与跨 IP 静默冷却窗（防 115 跨省瞬移），额外返回 `newly_reserved`。"""
    aid = int(account_id or 0)
    limit = int(max_concurrent_ips or 0)
    cooldown = max(0, min(86400, int(ip_switch_cooldown_sec or 0)))
    if aid <= 0 or (limit <= 0 and cooldown <= 0):
        return True, None, "", False

    vkey = str(viewer_key or "").strip()[:128] or compute_strict_viewer_key(client_ip, device_id)
    now_dt = _utc_now_naive(now)
    eff_hold = 25
    hold_until = now_dt + timedelta(seconds=eff_hold)

    with _RESERVE_LOCK:
        bind_id = _bind_scope_id(db)
        sweep_expired_strict_leases(db, account_id=aid, now=now_dt, retain_cooldown_sec=cooldown)

        existing = db.execute(
            select(Dl2StrictLease).where(
                Dl2StrictLease.account_id == aid,
                Dl2StrictLease.viewer_key == vkey,
            )
        ).scalars().first()
        if existing is not None and existing.state in ("reserved", "active") and existing.lease_hold_until > now_dt:
            if existing.state == "active":
                return True, int(existing.id), "", False
            existing.drive_key = str(drive_key or existing.drive_key)[:32]
            existing.client_ip = str(client_ip or existing.client_ip)[:64]
            existing.device_id = str(device_id or existing.device_id)[:128]
            if path_hash:
                existing.path_hash = str(path_hash)[:64]
            if existing.lease_hold_until < hold_until:
                existing.lease_hold_until = hold_until
            existing.updated_at = now_dt
            db.flush()
            lid = int(existing.id)
            ref_key = (bind_id, lid)
            _stage_refs(db, ref_key, _refs(db, ref_key) + 1)
            return True, lid, "", True

        if cooldown > 0 and not _check_ip_switch_cooldown(
            db, account_id=aid, viewer_key=vkey, client_ip=client_ip, cooldown_sec=cooldown, now_dt=now_dt
        ):
            return False, None, "strict_lease_ip_switch_cooldown", False

        if limit > 0:
            active_count = int(
                db.execute(
                    select(func.count(Dl2StrictLease.id)).where(
                        Dl2StrictLease.account_id == aid,
                        Dl2StrictLease.state.in_(("reserved", "active")),
                        Dl2StrictLease.lease_hold_until > now_dt,
                    )
                ).scalar()
                or 0
            )
            if active_count >= limit:
                return False, None, "strict_lease_ip_limit", False

        if existing is not None:
            existing.drive_key = str(drive_key or existing.drive_key)[:32]
            existing.client_ip = str(client_ip or existing.client_ip)[:64]
            existing.device_id = str(device_id or existing.device_id)[:128]
            if path_hash:
                existing.path_hash = str(path_hash)[:64]
            existing.state = "reserved"
            existing.lease_hold_until = hold_until
            existing.updated_at = now_dt
            db.flush()
            lid = int(existing.id)
            _stage_refs(db, (bind_id, lid), 1)
            return True, lid, "", True

        row = Dl2StrictLease(
            account_id=aid,
            drive_key=str(drive_key or "")[:32],
            viewer_key=vkey,
            client_ip=str(client_ip or "")[:64],
            device_id=str(device_id or "")[:128],
            path_hash=str(path_hash or "")[:64],
            state="reserved",
            lease_hold_until=hold_until,
            created_at=now_dt,
            updated_at=now_dt,
        )
        db.add(row)
        db.flush()
        lid = int(row.id)
        _stage_refs(db, (bind_id, lid), 1)
        return True, lid, "", True


def _build_commit_update_values(
    *,
    promote_to_active: bool,
    eff_cache: datetime | None,
    eff_upstream: datetime | None,
    eff_hold: datetime,
    eff_protect: datetime | None,
    now_dt: datetime,
    eff_drive: str,
    eff_ip: str,
    eff_dev: str,
    eff_ph: str,
) -> dict[str, object]:
    vals: dict[str, object] = {
        "cache_valid_until": eff_cache,
        "upstream_valid_until": eff_upstream,
        "lease_hold_until": case(
            (Dl2StrictLease.lease_hold_until < eff_hold, eff_hold),
            else_=Dl2StrictLease.lease_hold_until,
        ),
        "updated_at": now_dt,
    }
    if promote_to_active:
        vals["state"] = "active"
    if eff_drive:
        vals["drive_key"] = eff_drive
    if eff_ip:
        vals["client_ip"] = eff_ip
    if eff_dev:
        vals["device_id"] = eff_dev
    if eff_ph:
        vals["path_hash"] = eff_ph
    if eff_protect is not None:
        vals["replica_protect_until"] = case(
            (
                (Dl2StrictLease.replica_protect_until.is_(None))
                | (Dl2StrictLease.replica_protect_until < eff_protect),
                eff_protect,
            ),
            else_=Dl2StrictLease.replica_protect_until,
        )
    return vals


def commit_strict_lease(
    db: Session,
    *,
    lease_id: int | None,
    fulfilled_account_id: int,
    drive_key: str,
    viewer_key: str,
    client_ip: str = "",
    device_id: str = "",
    path_hash: str = "",
    cache_valid_until: datetime | None = None,
    upstream_valid_until: datetime | None = None,
    lease_hold_until: datetime | None = None,
    replica_protect_until: datetime | None = None,
    max_concurrent_ips: int = 0,
    ip_switch_cooldown_sec: int = 0,
    now: datetime | None = None,
) -> int:
    """阶段 2（提交）：原子条件升格预占为 active 或续期既有 active，绝不复活已释放/过期租约；切号提交时按容量核验并原子释放原预占。"""
    aid = int(fulfilled_account_id or 0)
    if aid <= 0:
        if lease_id:
            release_strict_lease(db, lease_id, only_if_reserved=True)
        return 0

    now_dt = _utc_now_naive(now)
    vkey = str(viewer_key or "").strip()[:128] or compute_strict_viewer_key(client_ip, device_id)
    eff_hold = _utc_now_naive(lease_hold_until) if lease_hold_until is not None else (now_dt + timedelta(seconds=DEFAULT_STRICT_LEASE_HOLD_SEC))
    eff_cache = _utc_now_naive(cache_valid_until) if cache_valid_until is not None else None
    eff_upstream = _utc_now_naive(upstream_valid_until) if upstream_valid_until is not None else None
    eff_protect = _utc_now_naive(replica_protect_until) if replica_protect_until is not None else None
    eff_drive, eff_ip, eff_dev, eff_ph = str(drive_key or "")[:32], str(client_ip or "")[:64], str(device_id or "")[:128], str(path_hash or "")[:64]
    val_kw = dict(eff_cache=eff_cache, eff_upstream=eff_upstream, eff_hold=eff_hold, eff_protect=eff_protect, now_dt=now_dt, eff_drive=eff_drive, eff_ip=eff_ip, eff_dev=eff_dev, eff_ph=eff_ph)

    with _RESERVE_LOCK:
        bind_id = _bind_scope_id(db)
        if lease_id:
            lid_int = int(lease_id)
            orig = db.get(Dl2StrictLease, lid_int)
            # 同账号提交（或原预占已被删除/释放/过期）：严格条件原子 UPDATE，绝不复活已取消/过期租约
            if orig is None or int(orig.account_id) == aid:
                res_act = db.execute(
                    update(Dl2StrictLease)
                    .where(
                        Dl2StrictLease.id == lid_int,
                        Dl2StrictLease.account_id == aid,
                        Dl2StrictLease.viewer_key == vkey,
                        Dl2StrictLease.state == "reserved",
                        Dl2StrictLease.lease_hold_until > now_dt,
                    )
                    .values(**_build_commit_update_values(promote_to_active=True, **val_kw))
                )
                if int(getattr(res_act, "rowcount", 0) or 0) > 0:
                    _stage_refs(db, (bind_id, lid_int), 0)
                    db.flush()
                    db.expire_all()
                    return lid_int

                # 独立处理既有 active 租约续期，与 reserved 升格分离
                res_ren = db.execute(
                    update(Dl2StrictLease)
                    .where(
                        Dl2StrictLease.id == lid_int,
                        Dl2StrictLease.account_id == aid,
                        Dl2StrictLease.viewer_key == vkey,
                        Dl2StrictLease.state == "active",
                        Dl2StrictLease.lease_hold_until > now_dt,
                    )
                    .values(**_build_commit_update_values(promote_to_active=False, **val_kw))
                )
                if int(getattr(res_ren, "rowcount", 0) or 0) > 0:
                    db.flush()
                    db.expire_all()
                    return lid_int
                # 预占已被释放或过期，拒绝陈旧提交复活租约
                return 0

            # Failover 切号提交（原预占在另一账号）：原预占必须仍有效才允许切号，随后原子释放原预占
            if orig.state not in ("reserved", "active") or orig.lease_hold_until <= now_dt:
                return 0
            if orig.state == "reserved":
                ref_key = (bind_id, lid_int)
                rem_refs = _refs(db, ref_key) - 1
                if rem_refs > 0:
                    _stage_refs(db, ref_key, rem_refs)
                else:
                    _stage_refs(db, ref_key, 0)
                    db.execute(
                        update(Dl2StrictLease)
                        .where(Dl2StrictLease.id == lid_int, Dl2StrictLease.state == "reserved")
                        .values(state="released", client_ip="", updated_at=now_dt)
                    )
                    db.flush()

        # 切号目标账号或无 lease_id 直提路径：如提供 max_concurrent_ips / ip_switch_cooldown_sec 则强核目标容量与跨 IP 冷却
        limit = int(max_concurrent_ips or 0)
        cooldown = max(0, min(86400, int(ip_switch_cooldown_sec or 0)))
        sweep_expired_strict_leases(db, account_id=aid, now=now_dt, retain_cooldown_sec=cooldown)
        target = db.execute(
            select(Dl2StrictLease).where(Dl2StrictLease.account_id == aid, Dl2StrictLease.viewer_key == vkey)
        ).scalars().first()
        if target is not None and target.state in ("reserved", "active") and target.lease_hold_until > now_dt:
            tid = int(target.id)
            res_t = db.execute(
                update(Dl2StrictLease)
                .where(Dl2StrictLease.id == tid, Dl2StrictLease.state.in_(("reserved", "active")), Dl2StrictLease.lease_hold_until > now_dt)
                .values(**_build_commit_update_values(promote_to_active=True, **val_kw))
            )
            if int(getattr(res_t, "rowcount", 0) or 0) <= 0:
                return 0
            _stage_refs(db, (bind_id, tid), 0)
            db.flush()
            db.expire_all()
            return tid

        if cooldown > 0 and not _check_ip_switch_cooldown(
            db, account_id=aid, viewer_key=vkey, client_ip=eff_ip, cooldown_sec=cooldown, now_dt=now_dt
        ):
            return 0

        if limit > 0:
            active_count = int(
                db.execute(
                    select(func.count(Dl2StrictLease.id)).where(
                        Dl2StrictLease.account_id == aid, Dl2StrictLease.state.in_(("reserved", "active")), Dl2StrictLease.lease_hold_until > now_dt
                    )
                ).scalar()
                or 0
            )
            if active_count >= limit:
                return 0

        if target is None:
            target = Dl2StrictLease(
                account_id=aid, drive_key=eff_drive, viewer_key=vkey, client_ip=eff_ip, device_id=eff_dev, path_hash=eff_ph,
                state="active", cache_valid_until=eff_cache, upstream_valid_until=eff_upstream, lease_hold_until=eff_hold,
                replica_protect_until=eff_protect, created_at=now_dt, updated_at=now_dt,
            )
            db.add(target)
        else:
            target.drive_key, target.client_ip, target.device_id = eff_drive or target.drive_key, eff_ip or target.client_ip, eff_dev or target.device_id
            if eff_ph:
                target.path_hash = eff_ph
            target.state, target.cache_valid_until, target.upstream_valid_until = "active", eff_cache, eff_upstream
            target.lease_hold_until, target.replica_protect_until, target.updated_at = eff_hold, eff_protect, now_dt
        db.flush()
        return int(target.id)


def release_strict_lease(db: Session, lease_id: int | None, *, only_if_reserved: bool = False) -> bool:
    """释放未履约成功的预占租约（only_if_reserved=True 时遵循重叠预占引用计数并原子释放仍处于 reserved 的行，绝不误杀并发请求或已升格 active 租约）。"""
    if not lease_id:
        return False
    lid_int = int(lease_id)
    now_dt = _utc_now_naive()
    with _RESERVE_LOCK:
        bind_id = _bind_scope_id(db)
        ref_key = (bind_id, lid_int)
        if only_if_reserved:
            cur_refs = _refs(db, ref_key)
            if cur_refs > 1:
                _stage_refs(db, ref_key, cur_refs - 1)
                return False
            _stage_refs(db, ref_key, 0)
            res = db.execute(
                delete(Dl2StrictLease)
                .where(Dl2StrictLease.id == lid_int, Dl2StrictLease.state == "reserved")
            )
            db.flush()
            db.expire_all()
            return int(getattr(res, "rowcount", 0) or 0) > 0
        _stage_refs(db, ref_key, 0)
        if db.execute(delete(Dl2StrictLease).where(Dl2StrictLease.id == lid_int, Dl2StrictLease.state == "reserved")).rowcount:
            return True
        res = db.execute(
            update(Dl2StrictLease)
            .where(Dl2StrictLease.id == lid_int)
            .values(state="released", updated_at=now_dt)
        )
        db.flush()
        db.expire_all()
        return int(getattr(res, "rowcount", 0) or 0) > 0


def get_strict_lease_summary(db: Session, *, now: datetime | None = None) -> dict[int, int]:
    """按账号统计当前未过期的活跃/预占严格 302 租约数（供工作台展示）。"""
    now_dt = _utc_now_naive(now)
    rows = db.execute(
        select(Dl2StrictLease.account_id, func.count(Dl2StrictLease.id))
        .where(
            Dl2StrictLease.state.in_(("reserved", "active")),
            Dl2StrictLease.lease_hold_until > now_dt,
        )
        .group_by(Dl2StrictLease.account_id)
    ).all()
    return {int(aid): int(cnt or 0) for aid, cnt in rows}


def get_strict_lease_details(
    db: Session,
    *,
    account_cooldowns: dict[int, int] | None = None,
    now: datetime | None = None,
    max_rows: int = 2000,
) -> dict[int, dict[str, list[dict[str, object]]]]:
    """单次查询返回各账号当前活跃租约与仍在冷却期内的跨 IP 冷却明细（供工作台弹窗展示，0 N+1）。"""
    now_dt = _utc_now_naive(now)
    cooldown_map = {int(k): max(0, min(86400, int(v or 0))) for k, v in (account_cooldowns or {}).items() if int(k or 0) > 0}
    max_cd = max(cooldown_map.values(), default=0)
    earliest = now_dt - timedelta(seconds=max_cd) if max_cd > 0 else now_dt
    rows = db.execute(
        select(Dl2StrictLease)
        .where(
            (Dl2StrictLease.lease_hold_until > earliest) | (Dl2StrictLease.updated_at > earliest)
        )
        .order_by(Dl2StrictLease.lease_hold_until.desc(), Dl2StrictLease.updated_at.desc())
        .limit(max(50, int(max_rows or 2000)))
    ).scalars().all()
    out: dict[int, dict[str, list[dict[str, object]]]] = {}
    for row in rows:
        aid = int(row.account_id or 0)
        if aid <= 0:
            continue
        bucket = out.setdefault(aid, {"active": [], "cooldown": []})
        if row.state in ("reserved", "active") and row.lease_hold_until > now_dt:
            rem_sec = max(1, int((row.lease_hold_until - now_dt).total_seconds()))
            bucket["active"].append({
                "client_ip": str(row.client_ip or "") or str(row.viewer_key or ""),
                "viewer_key": str(row.viewer_key or ""),
                "drive_key": str(row.drive_key or ""),
                "state": str(row.state or "active"),
                "lease_hold_until": row.lease_hold_until.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "expires_in_sec": rem_sec,
            })
            continue
        cd_sec = cooldown_map.get(aid, 0)
        if cd_sec > 0 and str(row.client_ip or "").strip() and row.state in ("reserved", "active", "expired", "released"):
            anchor = max(row.lease_hold_until, row.updated_at) if row.updated_at else row.lease_hold_until
            cd_until = anchor + timedelta(seconds=cd_sec)
            if cd_until > now_dt:
                rem_cd = max(1, int((cd_until - now_dt).total_seconds()))
                bucket["cooldown"].append({
                    "client_ip": str(row.client_ip or ""),
                    "subnet": compute_ip_subnet_prefix(row.client_ip, ipv4_prefix=24, ipv6_prefix=64),
                    "drive_key": str(row.drive_key or ""),
                    "state": "cooldown",
                    "cooldown_until": cd_until.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "cooldown_remaining_sec": rem_cd,
                })
    return out


def clear_account_leases_and_cooldowns(db: Session, *, account_id: int) -> dict[str, int]:
    """应急清空指定账号全部活跃 IP 租约与跨 IP 冷却记录（运维手动解冻入口）。"""
    aid = int(account_id or 0)
    if aid <= 0:
        return {"cleared_active": 0, "cleared_cooldown": 0, "cleared_total": 0}
    now_dt = _utc_now_naive()
    with _RESERVE_LOCK:
        bind_id = _bind_scope_id(db)
        rows = db.execute(select(Dl2StrictLease).where(Dl2StrictLease.account_id == aid)).scalars().all()
        cleared_active = 0
        cleared_cooldown = 0
        for row in rows:
            _stage_refs(db, (bind_id, int(row.id)), 0)
            if row.state in ("reserved", "active") and row.lease_hold_until > now_dt:
                cleared_active += 1
            else:
                cleared_cooldown += 1
        db.execute(update(Dl2StrictLease).where(Dl2StrictLease.account_id == aid)
                   .values(state="released", lease_hold_until=now_dt))
        res = db.execute(delete(Dl2StrictLease).where(Dl2StrictLease.account_id == aid,
            Dl2StrictLease.replica_protect_until.is_(None) | (Dl2StrictLease.replica_protect_until <= now_dt)))
        db.flush()
        db.expire_all()
        cleared_total = max(cleared_active + cleared_cooldown, int(getattr(res, "rowcount", 0) or 0))
    return {
        "cleared_active": cleared_active,
        "cleared_cooldown": cleared_cooldown,
        "cleared_total": cleared_total,
    }
