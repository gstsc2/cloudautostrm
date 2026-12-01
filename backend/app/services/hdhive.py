"""HDHive 资源站账号服务：签到、积分查询、资源解锁（受 auto_unlock_max_points 限制）。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.hdhive_account import HDHiveAccount

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _headers(account: HDHiveAccount) -> dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if account.access_token:
        headers["Authorization"] = f"Bearer {account.access_token}"
    if account.client_id:
        headers["X-Client-Id"] = account.client_id
    return headers


def checkin_account(db: Session, account: HDHiveAccount) -> dict[str, Any]:
    """触发 HDHive / RE0 (re0.me) 每日签到，更新 last_checkin_at / last_checkin_result / points。"""
    from app.services.resource_search import execute_re0_checkin_request

    if not account.access_token:
        account.last_error = "缺少 Cookie 或 access_token，无法签到"
        db.flush()
        return {"ok": False, "points": account.points, "message": account.last_error}

    res = execute_re0_checkin_request(
        account.base_url or "https://re0.me",
        credential=str(account.access_token or ""),
        next_action=str(account.client_id or ""),
        is_gambler=bool(account.checkin_is_gambler),
    )
    ok = bool(res.get("ok"))
    msg = str(res.get("message") or ("签到成功" if ok else "签到失败"))
    if res.get("points") is not None:
        try:
            account.points = int(res["points"])
        except (TypeError, ValueError):
            logger.debug("hdhive parse points skipped: %s", res.get("points"))
    elif ok and int(res.get("points_awarded") or 0) != 0:
        account.points = int(account.points or 0) + int(res.get("points_awarded") or 0)

    account.last_checkin_at = _now()
    account.last_checkin_result = msg[:1000]
    account.last_error = None if ok else msg[:1000]
    db.flush()
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="hdhive",
            action="checkin",
            status="success" if ok else "failed",
            trigger="checkin",
            target_type="hdhive_account",
            target_id=str(account.id),
            target_name=account.name,
            summary=f"HDHive/RE0 签到：{msg[:200]}",
        )
    except Exception as log_exc:
        logger.debug("hdhive checkin operation log skipped: %s", log_exc)
    return {"ok": ok, "points": account.points, "message": msg}


def unlock_resource(
    db: Session,
    account: HDHiveAccount,
    *,
    resource_id: str,
    cost_points: int = 0,
) -> dict[str, Any]:
    """解锁 HDHive 付费资源：若 cost_points 超过 auto_unlock_max_points 上限则拒绝。"""
    max_pts = int(account.auto_unlock_max_points or 0)
    if cost_points > 0 and max_pts > 0 and cost_points > max_pts:
        return {
            "ok": False,
            "message": f"所需积分 {cost_points} 超过自动解锁上限 {max_pts}，已拦截",
            "share_url": None,
        }
    if not account.access_token:
        return {"ok": False, "message": "缺少 access_token，无法解锁", "share_url": None}

    from app.core.net_safety import validate_outbound_url

    try:
        safe_base = validate_outbound_url(account.base_url).rstrip("/")
    except ValueError as exc:
        account.last_error = f"HDHive 地址不合法：{exc}"
        db.flush()
        return {"ok": False, "message": account.last_error, "share_url": None}

    url = f"{safe_base}/api/v1/resources/{resource_id}/unlock"
    try:
        resp = requests.post(url, headers=_headers(account), json={}, timeout=15, allow_redirects=False)
        resp.raise_for_status()
        payload = resp.json() if resp.content else {}
    except Exception as exc:
        account.last_error = f"解锁失败：{exc}"
        db.flush()
        return {"ok": False, "message": account.last_error, "share_url": None}

    data = payload.get("data") if isinstance(payload, dict) else {}
    share_url = (data or {}).get("url") or (data or {}).get("share_url") if isinstance(data, dict) else None
    if cost_points > 0 and account.points >= cost_points:
        account.points -= cost_points
    account.last_error = None
    db.flush()
    return {"ok": True, "message": "解锁成功", "share_url": share_url, "points": account.points}


def run_due_hdhive_checkins(db: Session) -> dict[str, int]:
    """为所有启用且开启自动签到、今日尚未签到的 HDHive 账号执行签到。"""
    today = _now().date()
    accounts = list(
        db.scalars(
            select(HDHiveAccount).where(
                HDHiveAccount.enabled.is_(True),
                HDHiveAccount.checkin_enabled.is_(True),
            )
        ).all()
    )
    checked = 0
    ok_cnt = 0
    failed = 0
    for acc in accounts:
        last = acc.last_checkin_at
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if last.date() >= today and not acc.last_error:
                continue
        checked += 1
        res = checkin_account(db, acc)
        if res.get("ok"):
            ok_cnt += 1
        else:
            failed += 1
    return {"checked": checked, "ok": ok_cnt, "failed": failed}
