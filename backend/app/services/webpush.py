"""T9: Web Push (VAPID / RFC 8291) 订阅管理与推送发送服务。"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.models.push_subscription import PushSubscription
from app.models.system_config import SystemConfig
from app.services import operation_logs

logger = logging.getLogger(__name__)

VAPID_CONFIG_KEY = "webpush_vapid"
DEFAULT_VAPID_SUBJECT = "mailto:admin@cloudautostrm.local"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _generate_vapid_keypair() -> dict[str, str]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return {
        "public_key": _b64url_encode(pub_raw),
        "private_key_pem": priv_pem,
        "subject": DEFAULT_VAPID_SUBJECT,
    }


def get_or_create_vapid_config(db: Session) -> dict[str, str]:
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == VAPID_CONFIG_KEY)).scalars().first()
    if row and row.config_json:
        try:
            parsed = json.loads(row.config_json)
            if isinstance(parsed, dict) and parsed.get("public_key") and parsed.get("private_key_pem"):
                return {
                    "public_key": str(parsed["public_key"]),
                    "private_key_pem": str(parsed["private_key_pem"]),
                    "subject": str(parsed.get("subject") or DEFAULT_VAPID_SUBJECT),
                }
        except Exception as exc:
            logger.warning("解析 VAPID 配置失败，将重新生成: %s", exc)
    cfg = _generate_vapid_keypair()
    if row is None:
        row = SystemConfig(config_key=VAPID_CONFIG_KEY, config_json=json.dumps(cfg, ensure_ascii=False))
        db.add(row)
    else:
        row.config_json = json.dumps(cfg, ensure_ascii=False)
    db.flush()
    return cfg


def get_vapid_public_key(db: Session) -> str:
    cfg = get_or_create_vapid_config(db)
    return cfg["public_key"]


def subscribe_push(
    db: Session,
    *,
    endpoint: str,
    p256dh: str,
    auth: str,
    ua: str | None = None,
) -> PushSubscription:
    ep = str(endpoint or "").strip()
    k_p256 = str(p256dh or "").strip()
    k_auth = str(auth or "").strip()
    if not ep.lower().startswith("https://") or len(ep) > 512:
        raise bad_request("WEBPUSH_SUBSCRIPTION_INVALID", "推送 endpoint 必须为合法 https:// URL 且长度不超过 512")
    try:
        from app.core.net_safety import validate_outbound_url

        validate_outbound_url(ep, allow_private_networks=False, allow_loopback=False, resolve_dns=True)
    except ValueError as exc:
        raise bad_request("WEBPUSH_SUBSCRIPTION_INVALID", f"推送 endpoint 地址不安全：{exc}") from exc
    if not k_p256 or not k_auth:
        raise bad_request("WEBPUSH_SUBSCRIPTION_INVALID", "缺少 Web Push 加密密钥（keys.p256dh / keys.auth）")

    row = db.execute(select(PushSubscription).where(PushSubscription.endpoint == ep)).scalars().first()
    if row is None:
        row = PushSubscription(
            endpoint=ep,
            p256dh=k_p256[:255],
            auth=k_auth[:128],
            ua=(str(ua or "")[:512] or None),
            fail_count=0,
            enabled=True,
        )
        db.add(row)
    else:
        row.p256dh = k_p256[:255]
        row.auth = k_auth[:128]
        if ua:
            row.ua = str(ua)[:512]
        row.fail_count = 0
        row.enabled = True
    db.flush()
    return row


def unsubscribe_push(db: Session, *, endpoint: str) -> bool:
    ep = str(endpoint or "").strip()
    if not ep:
        return False
    row = db.execute(select(PushSubscription).where(PushSubscription.endpoint == ep)).scalars().first()
    if row is None:
        return False
    row.enabled = False
    db.flush()
    return True


def list_push_subscriptions(db: Session) -> list[PushSubscription]:
    return list(db.scalars(select(PushSubscription).order_by(PushSubscription.id.desc())).all())


def _call_pywebpush(
    *,
    subscription_info: dict[str, Any],
    data_json: str,
    vapid_private_key: str,
    vapid_claims: dict[str, str],
) -> None:
    import requests
    from pywebpush import webpush

    from app.core.net_safety import validate_outbound_url
    from app.core.outbound import apply_outbound_proxies

    endpoint = str(subscription_info.get("endpoint") or "").strip()
    if not endpoint.lower().startswith("https://"):
        raise ValueError("Web Push endpoint 必须使用 https://")
    validate_outbound_url(endpoint, allow_private_networks=False, allow_loopback=False, resolve_dns=True)

    # v2.38.2 P2-1: 发信期禁用重定向并继承全局 notify 出站代理
    sess = requests.Session()
    sess.max_redirects = 0
    apply_outbound_proxies(sess, "notify", target_url=endpoint)
    try:
        webpush(
            subscription_info=subscription_info,
            data=data_json,
            vapid_private_key=vapid_private_key,
            vapid_claims=vapid_claims,
            ttl=86400,
            timeout=10,
            requests_session=sess,
        )
    finally:
        sess.close()


def send_webpush_to_all(
    db: Session,
    title: str,
    content: str,
    *,
    url: str = "/",
    tag: str = "cloudautostrm-push",
) -> dict[str, Any]:
    """向所有 enabled=True 的浏览器订阅发送 Web Push；410/404 自动禁用该订阅，不抛出异常。"""
    subs = list(
        db.scalars(
            select(PushSubscription)
            .where(PushSubscription.enabled.is_(True))
            .order_by(PushSubscription.id.asc())
        ).all()
    )
    if not subs:
        return {"channel": "webpush", "ok": True, "total": 0, "sent": 0, "failed": 0, "disabled": 0}

    vapid = get_or_create_vapid_config(db)
    payload_str = json.dumps(
        {
            "title": str(title or "cloudautostrm")[:120],
            "body": str(content or "")[:400],
            "url": str(url or "/"),
            "icon": "/icon-192x192.png",
            "tag": tag,
        },
        ensure_ascii=False,
    )
    now_utc = datetime.now(timezone.utc)
    sent = 0
    failed = 0
    disabled = 0
    errors: list[str] = []

    for sub in subs:
        sub_info = {
            "endpoint": sub.endpoint,
            "keys": {
                "p256dh": sub.p256dh,
                "auth": sub.auth,
            },
        }
        try:
            _call_pywebpush(
                subscription_info=sub_info,
                data_json=payload_str,
                vapid_private_key=vapid["private_key_pem"],
                vapid_claims={"sub": vapid["subject"]},
            )
            sub.last_ok_at = now_utc
            sub.fail_count = 0
            sent += 1
        except Exception as exc:
            resp = getattr(exc, "response", None)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            sub.fail_count = int(sub.fail_count or 0) + 1
            if status_code in {404, 410}:
                sub.enabled = False
                disabled += 1
                logger.info("Web Push 订阅已失效（HTTP %s），自动禁用 id=%s", status_code, sub.id)
            else:
                failed += 1
                errors.append(f"id={sub.id}: {str(exc)[:120]}")
                logger.warning("Web Push 发送失败 id=%s status=%s err=%s", sub.id, status_code, exc)

    db.flush()
    ok = (sent > 0) or (failed == 0)
    try:
        operation_logs.write_operation_log(
            db,
            module="webpush",
            action="send",
            status="success" if ok else "failed",
            trigger="runtime",
            target_type="push_subscription",
            target_name=str(title or "webpush")[:128],
            summary=f"Web Push 发送：成功 {sent}/{len(subs)}，自动禁用过期 {disabled}，失败 {failed}",
            detail={"sent": sent, "disabled": disabled, "failed": failed, "errors": errors[:5]},
        )
    except Exception as log_exc:
        logger.debug("write webpush oplog failed: %s", log_exc)

    return {
        "channel": "webpush",
        "ok": ok,
        "total": len(subs),
        "sent": sent,
        "failed": failed,
        "disabled": disabled,
        "errors": errors[:5],
    }
