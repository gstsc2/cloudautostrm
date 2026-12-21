"""Daily site check-ins. No Session survives a network request."""

from datetime import datetime, timezone
import logging
from threading import Lock
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models.hdhive_account import HDHiveAccount
from app.models.resource_search_source import ResourceSearchSource
from app.services import operation_logs, resource_search as search

logger = logging.getLogger(__name__)
_running = Lock()


def _juying(cfg):
    from app.core.net_safety import validate_outbound_url
    from app.services.resource_search_providers import resolve_juying_proxies

    app_id = str(cfg.get("username") or "").strip()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; cloudautostrm/2.36)", "Accept": "application/json"}
    token = str(cfg["token"]).strip()
    if app_id:
        headers.update({"X-App-Id": app_id, "X-App-Key": token})
    else:
        headers["X-API-Key"] = token
    try:
        server = validate_outbound_url(str(cfg.get("server") or "https://www.jying.top").strip()).rstrip("/")
        path = "/api/dev/checkin/do/" if app_id else "/api/key/v1/checkin/do/"
        resp = search.requests.post(server + path, headers=headers, json={}, proxies=resolve_juying_proxies(server),
                                    timeout=15, allow_redirects=False)
        body = search._safe_resp_json(resp)
        msg = str(body.get("message") or "").strip()
        if resp.status_code in (401, 403):
            return dict(ok=False, auth_error=True, message="聚影凭据无效，自动签到已暂停，请更新凭据")
        success = resp.status_code < 400 and str(body.get("status") or "").lower() in ("success", "ok", "")
        done = ("已签到" in msg or body.get("checked_today") is True
                or str(body.get("code") or "").lower() in ("already_checked_in", "already_checked"))
        ok = success or done
        return dict(ok=ok, checked_today=done or (success and bool(body.get("checked_today", True))),
                    today=body.get("today"), message=msg or ("签到成功" if ok else f"签到失败 HTTP {resp.status_code}"))
    except Exception as exc:
        return dict(ok=False, message=f"聚影签到请求失败：{type(exc).__name__}")


def _site(factory, key):
    with factory() as reader:
        source = reader.scalar(select(ResourceSearchSource).where(ResourceSearchSource.key == key))
    if not source or not source.enabled:
        return
    cfg = search._loads(source.config_json or "")
    now = datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    if (not str(cfg.get("token") or "").strip() or not cfg.get("checkin_enabled", True)
            or cfg.get("last_checkin_date") == today or search._checkin_schedule_skip_reason(cfg, now)):
        return
    if key == "juying":
        result = _juying(cfg)
    else:
        result = search.execute_re0_checkin_request(
            str(cfg.get("server") or "https://re0.me").strip().rstrip("/"),
            credential=str(cfg["token"]).strip(), next_action=str(cfg.get("username") or "").strip(),
            is_gambler=bool(cfg.get("checkin_is_gambler")),
        )
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg.update(last_checkin_at=stamp, last_checkin_result=str(result.get("message") or "")[:500])
    if result.get("ok"):
        if result.get("checked_today"):
            cfg["last_checkin_date"] = result.get("today") or today
        search._clear_checkin_failure_state(cfg)
    else:
        search._record_checkin_failure_state(cfg, now_utc=now, now_iso=stamp, auth_error=bool(result.get("auth_error")))
    with factory() as writer:
        row = writer.get(ResourceSearchSource, source.id, with_for_update=True)
        if not row or not row.enabled or row.key != key or row.config_json != source.config_json:
            return
        row.config_json = search._dumps(cfg)
        operation_logs.write_operation_log(
            writer, module="resource_search", action="checkin", trigger="scheduler",
            status="success" if result.get("ok") else "failed", target_type="resource_search_source",
            target_id=key, target_name="聚影（jying.top）" if key == "juying" else "RE0（re0.me）",
            summary=cfg["last_checkin_result"][:200],
        )
        writer.commit()
    return bool(result.get("ok"))


def _account(factory, account_id):
    with factory() as reader:
        account = reader.get(HDHiveAccount, account_id)
    if not account or not account.enabled or not account.checkin_enabled:
        return
    last = account.last_checkin_at
    if last and not account.last_error and last.date() >= datetime.now(timezone.utc).date():
        return

    if account.access_token:
        result = search.execute_re0_checkin_request(
            account.base_url or "https://re0.me", credential=account.access_token,
            next_action=account.client_id or "", is_gambler=bool(account.checkin_is_gambler),
        )
    else:
        result = {"ok": False, "message": "缺少 Cookie 或 access_token，无法签到"}
    ok = bool(result.get("ok"))
    message = str(result.get("message") or ("签到成功" if ok else "签到失败"))[:1000]
    with factory() as writer:
        current = writer.get(HDHiveAccount, account_id, with_for_update=True)
        if current is None or any(getattr(current, key) != getattr(account, key) for key in (
            "enabled", "checkin_enabled", "checkin_is_gambler", "base_url", "client_id", "access_token",
            "last_checkin_at", "last_error",
        )):
            return
        if result.get("points") is not None:
            try:
                current.points = int(result["points"])
            except (TypeError, ValueError):
                logger.warning("签到未返回有效积分 account=%s", account_id)
        elif ok:
            current.points += int(result.get("points_awarded") or 0)
        current.last_checkin_at = datetime.now(timezone.utc)
        current.last_checkin_result = message
        current.last_error = None if ok else message
        operation_logs.write_operation_log(
            writer, module="hdhive", action="checkin", trigger="checkin", status="success" if ok else "failed",
            target_type="hdhive_account", target_id=str(account_id), target_name=current.name,
            summary=f"HDHive/RE0 签到：{message[:200]}",
        )
        writer.commit()
    return ok


def run_checkins(factory, *, sites):
    # The 08:17 job can still be running when the 08:30 HDHive retry fires.
    if not _running.acquire(blocking=False):
        return {"skipped": True}
    try:
        jobs = [(_site, key) for key in ("juying", "re0")] if sites else []
        with factory() as reader:
            ids = reader.scalars(select(HDHiveAccount.id).where(
                HDHiveAccount.enabled.is_(True), HDHiveAccount.checkin_enabled.is_(True)))
            jobs.extend((_account, account_id) for account_id in ids)
        counts = {"ok": 0, "failed": 0}
        for run, key in jobs:
            try:
                success = run(factory, key)
            except Exception as exc:
                logger.warning("自动签到失败 account=%s error=%s", key, type(exc).__name__)
                success = False
            if success is not None:
                counts["ok" if success else "failed"] += 1
        return counts
    finally:
        _running.release()
