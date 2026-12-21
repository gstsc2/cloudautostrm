"""Observe only authenticated hop metadata and recent playback telemetry. Never modify trust configuration."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address, ip_address, ip_network
import logging
import re
from typing import Any

from sqlalchemy import select

from app.core.errors import ApiError
from app.core.internal_token import get_core_internal_token, verify_internal_loopback_request
from app.core.net_safety import is_verified_local_uds_scope

logger = logging.getLogger(__name__)

_VALID_SUSPECT_KINDS = frozenset({
    "untrusted_proxy_with_xff",
    "untrusted_domain_via_private_peer",
    "docker_bridge_gateway",
    "trusted_proxy_missing_xff",
    "audit_503",
})
_QUICK_TRUST_KINDS = frozenset({
    "untrusted_proxy_with_xff",
    "untrusted_domain_via_private_peer",
    "audit_503",
})
_KIND_PRIORITY = {
    "untrusted_proxy_with_xff": 4,
    "untrusted_domain_via_private_peer": 3,
    "trusted_proxy_missing_xff": 3,
    "docker_bridge_gateway": 2,
    "audit_503": 1,
}
_LOCAL_DOMAIN_SUFFIXES = (
    ".local",
    ".lan",
    ".home",
    ".home.arpa",
    ".internal",
    ".localdomain",
    ".intranet",
)
_DOCKER_BRIDGE_NET = ip_network("172.16.0.0/12")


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


def _is_docker_bridge_gateway(peer: Any) -> bool:
    return isinstance(peer, IPv4Address) and peer in _DOCKER_BRIDGE_NET and peer.packed[2] == 0 and peer.packed[3] == 1


def _sanitize_sample_host(raw_host: Any) -> str:
    text = str(raw_host or "").strip()
    if not text:
        return ""
    if "@" in text:
        text = text.rsplit("@", 1)[-1]
    text = re.split(r"[/\\?#\s]", text, maxsplit=1)[0]
    if text.startswith("[") and "]" in text:
        host = text[1:text.index("]")]
    elif text.count(":") == 1:
        host = text.split(":", 1)[0]
    else:
        host = text
    host = "".join(ch for ch in host.strip().lower().rstrip(".") if 32 < ord(ch) < 127)
    return host[:128]


def _is_local_or_intranet_host(host: str) -> bool:
    clean = _sanitize_sample_host(host)
    if not clean or clean == "localhost":
        return True
    try:
        addr = ip_address(clean)
        addr = getattr(addr, "ipv4_mapped", None) or addr
        return bool(addr.is_private or addr.is_loopback or addr.is_link_local)
    except ValueError as exc:
        logger.debug("host is not literal ip host=%r err=%s", clean, exc)
    if "." not in clean:
        return True
    return any(clean.endswith(sfx) for sfx in _LOCAL_DOMAIN_SUFFIXES)


def _verify_authentic_gateway_headers(request: Any) -> bool:
    if request is None:
        return False
    if get_core_internal_token():
        try:
            verify_internal_loopback_request(request)
            return True
        except ApiError as exc:
            logger.debug("admin proxy header token verification rejected: %s", exc)
            return False
    return bool(is_verified_local_uds_scope(getattr(request, "scope", None)))


def _fetch_go_suspected_proxies() -> list[dict[str, Any]]:
    from app.services.playback_sync import fetch_suspected_untrusted_proxies

    return fetch_suspected_untrusted_proxies()


def _recent_playback_unverified_proxy_counts(db, networks, *, hours: int = 24, limit: int = 3) -> list[tuple[str, int]]:
    """提取近 24 小时播放链路中触发 unverified_egress 拦截且尚未加白的反代来源 IP（CIDR, 命中次数）。"""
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
    counts: OrderedDict[str, int] = OrderedDict()
    for raw_ip in rows:
        try:
            peer = ip_address(normalize_ip(raw_ip))
        except ValueError as exc:
            logger.debug("skip invalid playback proxy peer ip=%r err=%s", raw_ip, exc)
            continue
        if not _eligible_proxy_peer(peer):
            continue
        if any(peer in net for net in networks):
            continue
        cidr = f"{peer}/{peer.max_prefixlen}"
        if cidr in counts:
            counts[cidr] += 1
        elif len(counts) < limit:
            counts[cidr] = 1
    return list(counts.items())


def _eligible_proxy_peer(peer: Any) -> bool:
    return (not (peer.is_unspecified or peer.is_multicast or peer.is_loopback)
            and (peer.is_private or peer.is_link_local))


def _merge_detected_item(
    merged: OrderedDict[str, dict[str, Any]],
    *,
    peer: Any,
    kind: str,
    sample_host: str = "",
    hit_count: int = 1,
) -> None:
    if kind not in _VALID_SUSPECT_KINDS:
        return
    if not _eligible_proxy_peer(peer):
        return
    if _is_docker_bridge_gateway(peer) and kind != "trusted_proxy_missing_xff":
        kind = "docker_bridge_gateway"
    peer_cidr = f"{peer}/{peer.max_prefixlen}"
    can_quick_trust = bool(kind in _QUICK_TRUST_KINDS and not _is_docker_bridge_gateway(peer))
    clean_host = _sanitize_sample_host(sample_host)
    hits = max(1, int(hit_count or 1))
    existing = merged.get(peer_cidr)
    if existing is None:
        merged[peer_cidr] = {
            "cidr": peer_cidr,
            "peer_cidr": peer_cidr,
            "kind": kind,
            "sample_host": clean_host,
            "hit_count": hits,
            "can_quick_trust": can_quick_trust,
        }
        return
    existing["hit_count"] = max(int(existing["hit_count"]), hits)
    if clean_host and not existing["sample_host"]:
        existing["sample_host"] = clean_host
    if _KIND_PRIORITY.get(kind, 0) > _KIND_PRIORITY.get(str(existing["kind"]), 0):
        existing["kind"] = kind
        existing["can_quick_trust"] = can_quick_trust


def detect_proxy(request=None, trusted_proxy_cidrs=(), *, db=None):
    result: dict[str, Any] = dict(
        viewer_egress="",
        egress_trust="unknown",
        suggested_cidr="",
        requires_confirmation=False,
        source="admin_request",
        playback_suggested_cidrs=[],
        detected_proxies=[],
        impact_note="Trusting this hop lets it assert viewer IPs and affects account exposure limits.",
    )
    networks = []
    for raw_cidr in trusted_proxy_cidrs or ():
        try:
            networks.append(ip_network(raw_cidr, strict=False))
        except ValueError as exc:
            logger.debug("skip invalid trusted proxy cidr=%r err=%s", raw_cidr, exc)
            continue

    merged: OrderedDict[str, dict[str, Any]] = OrderedDict()

    if _verify_authentic_gateway_headers(request):
        try:
            headers = request.headers
            peer = ip_address(normalize_ip(headers.get("X-CloudAutoStrm-Observed-Peer", "")))
            raw = str(headers.get("X-CloudAutoStrm-Raw-XFF", "") or "").strip()
            raw_host = _sanitize_sample_host(headers.get("X-CloudAutoStrm-Raw-Host", ""))
            peer_trusted = any(peer in net for net in networks)
            eligible = _eligible_proxy_peer(peer)
            if eligible:
                result["suggested_cidr"] = f"{peer}/{peer.max_prefixlen}"
            chain = [ip_address(normalize_ip(x)) for x in raw.split(",") if x.strip()] if raw else []
            viewer = peer
            while chain and any(viewer in net for net in networks):
                viewer = chain.pop()
            trust = "trusted_proxy_verified" if raw else "direct_verified"
            if (raw and viewer == peer) or viewer.is_loopback or any(viewer in net for net in networks):
                trust = "ambiguous"
            is_bridge = _is_docker_bridge_gateway(peer)
            result.update(
                viewer_egress=str(viewer),
                egress_trust=trust,
                requires_confirmation=bool(eligible and raw and not peer_trusted and not is_bridge),
            )
            if eligible:
                if raw and not peer_trusted:
                    _merge_detected_item(
                        merged,
                        peer=peer,
                        kind="docker_bridge_gateway" if is_bridge else "untrusted_proxy_with_xff",
                        sample_host=raw_host,
                        hit_count=1,
                    )
                elif not raw and peer_trusted:
                    _merge_detected_item(
                        merged,
                        peer=peer,
                        kind="trusted_proxy_missing_xff",
                        sample_host=raw_host,
                        hit_count=1,
                    )
                elif not raw and not peer_trusted and peer.is_private:
                    if is_bridge:
                        _merge_detected_item(merged, peer=peer, kind="docker_bridge_gateway", sample_host=raw_host, hit_count=1)
                    elif raw_host and not _is_local_or_intranet_host(raw_host):
                        _merge_detected_item(
                            merged,
                            peer=peer,
                            kind="untrusted_domain_via_private_peer",
                            sample_host=raw_host,
                            hit_count=1,
                        )
        except (ValueError, ApiError) as exc:
            logger.debug("admin proxy header detection skipped: %s", exc)

    for entry in _fetch_go_suspected_proxies():
        try:
            peer = ip_address(normalize_ip(entry.get("peer_ip", "")))
        except ValueError as exc:
            logger.debug("skip invalid go suspected proxy peer=%r err=%s", entry.get("peer_ip"), exc)
            continue
        kind = str(entry.get("kind") or "").strip()
        if kind not in _VALID_SUSPECT_KINDS:
            continue
        peer_trusted = any(peer in net for net in networks)
        if kind == "trusted_proxy_missing_xff":
            if not peer_trusted:
                continue
        elif peer_trusted:
            continue
        _merge_detected_item(
            merged,
            peer=peer,
            kind=kind,
            sample_host=str(entry.get("sample_host") or ""),
            hit_count=int(entry.get("hit_count") or 1),
        )

    audit_counts = _recent_playback_unverified_proxy_counts(db, networks)
    for cidr, hits in audit_counts:
        try:
            peer = ip_address(cidr.split("/", 1)[0])
        except ValueError as exc:
            logger.debug("skip invalid audit_503 cidr=%r err=%s", cidr, exc)
            continue
        _merge_detected_item(merged, peer=peer, kind="audit_503", hit_count=hits)

    detected_list = list(merged.values())
    quick_cidrs = [item["peer_cidr"] for item in detected_list if item["can_quick_trust"]]
    result["detected_proxies"] = detected_list
    result["playback_suggested_cidrs"] = quick_cidrs
    if not result["requires_confirmation"] and quick_cidrs:
        first_cidr = quick_cidrs[0]
        result.update(
            viewer_egress=first_cidr.split("/", 1)[0],
            egress_trust="ambiguous",
            suggested_cidr=first_cidr,
            requires_confirmation=True,
            source="playback_telemetry",
            impact_note="最近播放链路检测到未加入信任名单的反向代理请求；确认是您自己管理的反代服务后再加入可信名单。",
        )
    return result
