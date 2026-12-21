"""Canonical physical identities and effective limits for compiled copies only."""
import hashlib

from .cloud115_identity import extract_115_uid


HARD_STATES = frozenset({"disabled", "frozen", "expired", "invalid"})


def min_positive(*values):
    return min((v for v in values if not isinstance(v, bool) and v and v > 0), default=0)


def identity(drive, aid, key="", uid=""):
    if drive == "115":
        value = extract_115_uid(config={"uid": uid, "identity_key": key})
        # Rebuild the suffix from the trusted owner, never from an alias.
        return f"115:{value}" if value else f"115:unknown:{int(aid)}"
    raw = str(key or uid or "").strip().casefold()
    prefix = f"{drive}:"
    if not raw or raw == f"{drive}:acct:{aid}":
        return f"{drive}:acct:{aid}"
    if raw.startswith(prefix + "hash:") and len(raw) == len(prefix) + 69:
        return raw
    raw = raw.removeprefix(prefix + "custom:") if raw.startswith(prefix + "custom:") else raw.removeprefix(prefix)
    if len(prefix + "custom:" + raw) > 128:
        raw = "hash:" + hashlib.sha256(raw.encode()).hexdigest()
    else:
        raw = "custom:" + raw
    return prefix + raw


def physical_key(node, aid, drive):
    return identity(drive, aid, getattr(node, "identity_key", ""), getattr(node, "uid", ""))


def merge_limits(accounts, effective):
    """Only enabled aliases constrain the physical budget. Zero means unset."""
    groups = {}
    for node in accounts:
        node.identity_key = physical_key(node, node.account_id, node.drive_type)
        if effective[node.account_id].enabled:
            groups.setdefault(node.identity_key, []).append(node)
    for aliases in groups.values():
        daily = min_positive(*(n.daily_redirect_limit for n in aliases))
        qps = min_positive(*(n.max_qps for n in aliases))
        limit = min_positive(*(effective[n.account_id].max_egress for n in aliases))
        history = max(n.custom_ip_history_min for n in aliases)
        for node in aliases:
            node.daily_redirect_limit, node.max_qps = daily, qps
            node.custom_max_egress = effective[node.account_id].max_egress = limit
            node.custom_ip_history_min = history
            effective[node.account_id].ip_history_min = max(effective[node.account_id].ip_history_min, history)
