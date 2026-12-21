"""Optional local extensions. An OSS installation never needs the private packages."""
from __future__ import annotations

import copy
import importlib
import importlib.util
import logging
from pathlib import Path
import sys
import threading
import time

from app.core.errors import forbidden
from app.core.settings import settings
from app.services import core_client

_log = logging.getLogger(__name__)
evidence_lock = threading.RLock()
_lock = evidence_lock
EVIDENCE_FILES = ("license_device_key.json", "license.json", "license_lease.json",
                  "license_legacy_entitlement.json", "license_time_anchor.json", "license_legacy_offline.json")
_POLICY_KEYS = (
    "multi_account_pool", "topology_v2", "strict_lease", "replica_auto_materialize",
    "cas_auto_failover", "pan123_auto_ephemeral", "scan_115_flat", "media_smart_wash",
    "media_ai_identify", "assistant_runtime", "openlist_pro_driver", "rules_hot_update",
    "mediainfo_pro_cloud_cache",
)
_cached = None
_generation = time.time_ns()
_domains = {"routing": 0, "pan123": 5, "scan115": 6, "quality": 7, "identify": 8, "assistant": 9, "openlist": 10}


def hook():
    if not core_client.is_local_core_available():
        return None
    package = "cloudautostrm_core"
    if importlib.util.find_spec(package) is None:
        root = Path(__file__).resolve().parents[3] / "core"
        if not (root / package / "license_hook.py").is_file():
            return None
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
    try:
        return importlib.import_module(package + ".license_hook")
    except (ImportError, OSError) as exc:
        _log.warning("Local license service unavailable: %s", type(exc).__name__)
        return None


def standard_status():
    policy = dict(tier="standard", state="none", degraded=False, capabilities_mask=0,
                  allow_reverse_proxy_8097=True, allow_webdav=True, max_concurrent_proxy_streams=8,
                  max_device_seats=0)
    for key in (*_POLICY_KEYS, "cas_auto_rematerialize"):
        policy["allow_" + key] = False
    return {**policy, "effective_policy": policy, "features": [], "clock_rolled_back": False,
            "plan": "", "offline_until": None, "last_verified_at": None, "revoke_reason": "",
            "offline_grace_total_days": 14, "offline_grace_days_remaining": 0, "max_seats": 1,
            "seats_used": 0, "days_remaining": None, "grace_until": None, "legacy_grace_until": None,
            "expires_at": None, "fallback_max_version": None}


def invalidate():
    global _cached, _generation
    with _lock:
        _cached = None
        _generation = max(time.time_ns(), _generation + 1)


def generation():
    with _lock:
        return _generation


def _evidence_stamp(root):
    # Other workers can replace the lease or ledger inside the one-second cache TTL.
    stamp = []
    for name in (*EVIDENCE_FILES, "license_state_ledger.json"):
        try:
            st = (Path(root) / name).lstat()
        except FileNotFoundError:
            stamp.append(None)
        else:
            stamp.append((st.st_ino, st.st_mtime_ns, st.st_size))
    return tuple(stamp)


def _current(*, refresh=False, received=False):
    global _cached
    root = str(settings.resolved_app_data_dir)
    with _lock:
        api = hook()
        if api is None:
            if _cached:
                invalidate()
            return standard_status()
        stamp = time.monotonic()
        try:
            identity = root, _evidence_stamp(root)
        except OSError as exc:
            _log.warning("License evidence unavailable: %s", type(exc).__name__)
            invalidate()
            result = standard_status()
            for view in (result, result["effective_policy"]):
                view.update(state="online_recheck_required", degraded=True,
                            allow_media_ai_identify=True, allow_assistant_runtime=True)
            return result
        if _cached and _cached[0] != identity:
            invalidate()
        if refresh or received or not _cached or stamp >= _cached[1]:
            result = api.accept_server_evidence(root) if received else api.get_license_status(root)
            if _cached and _cached[2]["effective_policy"] != result["effective_policy"]:
                invalidate()
            _cached = (identity, stamp + 1, result)
        return _cached[2]


def status(*, refresh=False, received=False):
    return copy.deepcopy(_current(refresh=refresh, received=received))


def module(domain):
    if domain not in _domains or hook() is None:
        return None
    _current()
    name = "app.services.pro_engine." + domain
    try:
        if importlib.util.find_spec(name):
            return importlib.import_module(name)
    except (ImportError, OSError) as exc:
        _log.warning("Optional extension %s unavailable: %s", domain, type(exc).__name__)
    return None


def _available(domain):
    if domain not in _domains:
        return None
    policy = _current()["effective_policy"]
    bit = _domains[domain]
    if not policy.get("allow_" + _POLICY_KEYS[bit]):
        return None
    if domain not in ("assistant", "identify") and (
        policy["tier"] != "pro" or not policy["capabilities_mask"] & (1 << bit)
    ):
        return None
    ext = module(domain)
    return ext if ext and ext.available() else None


def enabled(domain):
    return _available(domain) is not None


def call(domain, method, fallback, /, *args, **kwargs):
    ext = _available(domain)
    if ext is None:
        return fallback
    return getattr(ext, method)(*args, **kwargs)


def rules_tokens():
    # Keep basic path parsing independent of the optional AI and image processing stack.
    if not _current()["effective_policy"]["allow_rules_hot_update"]:
        return frozenset(), ()
    ext = module("identify")
    return ext.active_rules_tokens() if ext else (frozenset(), ())


def try_run_115_flat_scan(*args, **kwargs):
    return call("scan115", "execute_115_flat_subtree_engine", False, *args, **kwargs)


def is_pro_active() -> bool:
    return str(_current().get("tier") or "") == "pro"


def require_pro(message: str = "此功能属于 Pro 进阶能力，请在『设置 → 授权与版本』激活授权后使用") -> None:
    if not is_pro_active():
        raise forbidden("LICENSE_PRO_REQUIRED", message)


def require_assistant():
    if not enabled("assistant"):
        raise forbidden("LICENSE_PRO_REQUIRED", "AI 运维助手属于 Pro 进阶能力，请在『设置 → 授权与版本』激活授权后使用")


def notify_dataplane_license_reloaded():
    if core_client.is_local_core_available():
        core_client.push_runtime_snapshot_best_effort()
