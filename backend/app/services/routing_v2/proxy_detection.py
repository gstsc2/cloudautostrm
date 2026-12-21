"""Observe only authenticated hop metadata and recent playback telemetry. Never modify trust configuration."""
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address, ip_network
import logging
import re

from sqlalchemy import select

from app.core.errors import ApiError
from app.core.internal_token import get_core_internal_token, verify_internal_loopback_request

logger = logging.getLogger(__name__)


def normalize_ip(raw):
    text = str(raw).strip()
    match = re.fullmatch(r"(?:\[([^\]]+)\]|(\d+\.\d+\.\d+\.\d+))(?::(\d+))?", text)
    if match:
        text = match[1] or match[2]
        if match[3] and int(match[3]) > 65535:
            raise ValueError("invalid port")
    if "%" in text:
        raise ValueError("scoped IP")
    addr = ip_address(text)
    addr = getattr(addr, "ipv4_mapped", None) or addr
    return "127.0.0.1" if addr.is_loopback else str(addr)


def _recent_playback_unverified_proxies(db, networks, *, hours: int = 24, limit: int = 3) -> list[str]:
    """提取近 24 小时播放链路中触发 unverified_egress 拦截且尚未加白的反代来源 IP（CIDR）。"""
    if db is None:
        return []
    from app.models.playback_record import PlaybackRecord

    cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
    rows = db.scalars(
        select(PlaybackRecord.client_ip)
        .where(
            PlaybackRecord.status_code == 503,
            PlaybackRecord.created_at >= cutoff,
            PlaybackRecord.client_ip.is_not(None),
            PlaybackRecord.error_reason.ilike("%unverified_egress%"),
        )
        .order_by(PlaybackRecord.id.desc())
        .limit(50)
    ).all()
    seen: set[str] = set()
    cidrs: list[str] = []
    for raw_ip in rows:
        try:
            peer = ip_address(normalize_ip(raw_ip))
        except ValueError as exc:
            logger.debug("skip invalid playback proxy peer ip=%r err=%s", raw_ip, exc)
            continue
        if peer.is_unspecified or peer.is_multicast or peer.is_loopback:
            continue
        if any(peer in net for net in networks):
            continue
        cidr = f"{peer}/{peer.max_prefixlen}"
        if cidr not in seen:
            seen.add(cidr)
            cidrs.append(cidr)
            if len(cidrs) >= limit:
                break
    return cidrs


def detect_proxy(request=None, trusted_proxy_cidrs=(), *, db=None):
    result = dict(viewer_egress="", egress_trust="unknown", suggested_cidr="", requires_confirmation=False,
                  source="admin_request", playback_suggested_cidrs=[],
                  impact_note="Trusting this hop lets it assert viewer IPs and affects account exposure limits.")
    networks = []
    for raw_cidr in trusted_proxy_cidrs or ():
        try:
            networks.append(ip_network(raw_cidr, strict=False))
        except ValueError as exc:
            logger.debug("skip invalid trusted proxy cidr=%r err=%s", raw_cidr, exc)
            continue
    if request is not None and get_core_internal_token():
        try:
            verify_internal_loopback_request(request)
            peer = ip_address(normalize_ip(request.headers.get("X-CloudAutoStrm-Observed-Peer", "")))
            raw = request.headers.get("X-CloudAutoStrm-Raw-XFF", "")
            result["suggested_cidr"] = f"{peer}/{peer.max_prefixlen}"
            chain = [ip_address(normalize_ip(x)) for x in raw.split(",")] if raw else []
            viewer = peer
            while chain and any(viewer in net for net in networks):
                viewer = chain.pop()
            trust = "trusted_proxy_verified" if raw else "direct_verified"
            if (raw and viewer == peer) or viewer.is_loopback or any(viewer in net for net in networks):
                trust = "ambiguous"
            result.update(viewer_egress=str(viewer), egress_trust=trust,
                          requires_confirmation=bool(raw) and not any(peer in net for net in networks))
        except (ValueError, ApiError) as exc:
            logger.debug("admin proxy header detection skipped: %s", exc)

    playback_cidrs = _recent_playback_unverified_proxies(db, networks)
    result["playback_suggested_cidrs"] = playback_cidrs
    if not result["requires_confirmation"] and playback_cidrs:
        first_cidr = playback_cidrs[0]
        result.update(
            viewer_egress=first_cidr.split("/", 1)[0],
            egress_trust="ambiguous",
            suggested_cidr=first_cidr,
            requires_confirmation=True,
            source="playback_telemetry",
            impact_note="最近播放链路检测到来自该反代节点的转发头（已拦截限 IP 网盘）；仅确认自己管理的反代后再加入白名单。",
        )
    return result
