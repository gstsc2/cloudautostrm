"""Playback errors cross trust boundaries. Publish only stable diagnostic codes."""
import ipaddress
import logging
import re
from urllib.parse import unquote

from app.core.errors import ApiError
from app.core.net_safety import _SENSITIVE_KEY_ALT

_SIGNALS = frozenset({
    "50006", "pan123_50006", "replicarecoveryfailed", "pan123_50006_recovery_failed", "recovery_failed",
    "client_aborted", "range_not_satisfiable", "not_found", "timeout", "protocol_error", "cross_ip",
    "cross_egress", "viewer_ip_mismatch", "max_egress_reached", "egress_capacity", "recent_ip_history",
    "daily_budget", "write_budget_exceeded", "storage_master_blocked", "replica_unavailable", "ledger_commit_failed",
    "authority_unavailable", "stale_permit", "stale_stream", "permit_missing", "local_denied",
    "admission_denied", "dl2_admission_denied", "unverified_egress", "account_disabled", "stale_policy",
    "risk_freeze", "risk_frozen", "resolve_budget", "upstream_error", "download_blocked",
    "quota_exhausted", "5113", "upstream_rate_limit", "rate_limit", "429", "unauthorized", "401", "403",
})
_PRIVATE = re.compile(
    r"(?i)://|\.sock\b|(?:^|[/\\])(?:run|var[/\\]run)[/\\]|[\r\n]|"
    rf"\b(?:{_SENSITIVE_KEY_ALT}|sig|api-key|basic|bearer)[\"']?\s*[:=]|\b(?:basic|bearer)\s+"
)
_IP_LITERAL = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}|[a-fA-F0-9]{0,4}:(?:[a-fA-F0-9]{0,4}:){1,7}[a-fA-F0-9]{0,4}(?:\.\d{1,3}){0,3}")


def _private_address(value):
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        logging.getLogger(__name__).debug("Non-address fragment in playback metadata")
        return False
    addr = getattr(addr, "ipv4_mapped", None) or addr
    return not addr.is_global or addr.is_reserved or addr.is_multicast


def public_field(value, fallback=""):
    raw = decoded = str(value or "")
    for _ in range(3):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    if _PRIVATE.search(decoded) or any(_private_address(m[0]) for m in _IP_LITERAL.finditer(decoded)):
        return fallback
    return raw


def diagnostic(value, fallback=""):
    text = str(value or "").strip()
    if text.lower() in _SIGNALS or re.fullmatch(
        r"HTTP [1-5]\d\d(?:: (?:context canceled|context deadline exceeded|upstream connection failed|"
        r"ssrf: outbound target blocked))?", text
    ):
        return text
    return fallback if text else ""


def playback_error(exc):
    code = getattr(exc, "code", "")
    if code not in {"DL2_TOKEN_INVALID", "DL2_INVALID_PATH", "DL2_DISABLED", "DL2_DRIVE_UNSUPPORTED", "DL2_PATH_NOT_FOUND",
                    "DL2_ADMISSION_DENIED", "DL2_NO_ACCOUNT", "DL2_MASTER_PLAYBACK_BLOCKED",
                    "DL2_UPSTREAM_FAILED", "DL2_CONFIG_UNAVAILABLE", "DL2_DRIVE_NOT_REDIRECTABLE",
                    "EDGE_DRIVE_FORBIDDEN", "AUTH_FORBIDDEN"}:
        code = "DL2_UPSTREAM_FAILED"
    message = "播放请求失败，请检查授权和媒体状态"
    if code == "DL2_CONFIG_UNAVAILABLE" and getattr(exc, "message", "") == "DirectPlaybackUnavailable":
        message = "DirectPlaybackUnavailable"
    return ApiError(code=code, message=message,
                    http_status=getattr(exc, "http_status", 502), detail=diagnostic(getattr(exc, "detail", "")) or None)
