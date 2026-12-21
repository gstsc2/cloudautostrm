"""Local STRM identities, minimal ff wire protocol and verified MediaInfo sidecars."""
from __future__ import annotations

import base64
from collections.abc import Sequence
from concurrent.futures import CancelledError
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import re
import threading
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, field_validator
import requests
from sqlalchemy import or_, select, tuple_

from app.core.errors import ApiError, bad_request
from app.core.net_safety import is_masked_secret_placeholder, is_same_origin, validate_outbound_url
from app.core.playback_contract import (
    Dl2InvalidPathError, normalize_dl2_path, resolve_dl2_drive_key, sanitize_dl2_anchor_param, verify_dl2_anchor,
)
from app.db.session import session_scope
from app.models.cas_store import CasHashCache as Cas
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Entry
from app.models.system_config import SystemConfig
from app.services import license_runtime, mediainfo_sync as sync, pro_engine_bridge
from app.services.library_health_rules import LibraryScope, local_scope_path
from app.services.outbound_probe_coordinator import CircuitOpenError, outbound_probe_coordinator

logger = logging.getLogger(__name__)
CONFIG_KEY = "mediainfo_cache_service_config"
_MAX_RESPONSE = 4 * 1024 * 1024
_SHA1 = re.compile(r"[0-9a-f]{40}")
_SAFE_TAG = re.compile(r"[A-Za-z0-9._+-]{1,32}")
# Same public trust anchor as the license verifier. Never accept response-supplied keys.
_PUBLIC_KEYS = {"prod-2026-k1": bytes.fromhex("6044380dca0ec6e63282e41d7b7642a813f02a191cd2e51abcd7950a978abb08")}
Key = tuple[str, int]


def _endpoint(url: str, *, resolve: bool = True) -> str:
    parts = urlsplit(url)
    if (parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None
            or any(c in url for c in "?#\\") or re.search(r"[\x00-\x20\x7f]", url)
            or not re.fullmatch(r"[/A-Za-z0-9_.~-]*", parts.path) or ".." in parts.path.split("/")):
        raise ValueError("ff 地址不能包含凭据、查询参数或非法路径")
    if resolve:
        validate_outbound_url(url, resolve_dns=True, allow_private_networks=False, allow_loopback=False)
    return url


class MediaInfoCacheConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    enabled: bool = True
    provider_mode: Literal["off", "custom_only", "official_pro", "auto"] = "auto"
    custom_ff_base_url: str = Field("", max_length=2048)
    custom_ff_api_token: str = Field("", max_length=2048, pattern=r"^[!-~]*$")
    official_pro_enabled: bool = True
    batch_size: int = Field(100, ge=1, le=500)
    timeout_sec: int = Field(10, ge=1, le=60)
    local_head_probe_enabled: bool = False
    local_head_probe_max_files: int = Field(200, ge=1, le=2000)
    local_head_probe_skip_high_risk: bool = True

    @field_validator("custom_ff_base_url")
    @classmethod
    def check_url(cls, value):
        return _endpoint(value, resolve=False) if value else ""


def validate_cache_config(incoming: dict, previous: dict | None = None) -> dict:
    if not isinstance(incoming, dict):
        raise ValueError(f"{CONFIG_KEY} 必须为 JSON 对象")
    old = previous or {}
    data = MediaInfoCacheConfig.model_validate({**old, **incoming}).model_dump()
    url, prev = data["custom_ff_base_url"], old.get("custom_ff_base_url")
    if url:
        _endpoint(url)
    if not url or (prev and not is_same_origin(prev, url)):
        data["custom_ff_api_token"] = ""
    elif is_masked_secret_placeholder(data["custom_ff_api_token"]) or "custom_ff_api_token" not in incoming:
        data["custom_ff_api_token"] = old.get("custom_ff_api_token", "") if prev else ""
    return data


def _read_config(db):
    raw = db.scalar(select(SystemConfig.config_json).where(SystemConfig.config_key == CONFIG_KEY))
    return MediaInfoCacheConfig.model_validate_json(raw or "{}")


def _public_config(data):
    return {**data, "custom_ff_api_token": "***" if data["custom_ff_api_token"] else ""}


def get_cache_config():
    with session_scope(auto_commit=False) as db:
        return _public_config(_read_config(db).model_dump())


def save_cache_config(payload: MediaInfoCacheConfig):
    try:
        # DNS can block. Validate between two short transactions and reject a stale edit.
        with session_scope(auto_commit=False) as db:
            old = _read_config(db)
        data = validate_cache_config(payload.model_dump(exclude_unset=True), old.model_dump())
        with session_scope() as db:
            row = db.scalar(select(SystemConfig).where(SystemConfig.config_key == CONFIG_KEY).with_for_update())
            current = MediaInfoCacheConfig.model_validate_json(row.config_json or "{}") if row else MediaInfoCacheConfig()
            if current != old:
                raise bad_request("VALIDATION_ERROR", "缓存配置已被修改，请刷新后重试")
            if row is None:
                row = SystemConfig(config_key=CONFIG_KEY)
                db.add(row)
            row.config_json = json.dumps(data)
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", "请检查 ff 缓存配置及地址的公网可达性") from exc
    return _public_config(data)


@dataclass(frozen=True)
class _Anchor:
    drive: str
    path: str
    aid: int
    fid: str
    size: int
    verified: bool


def _read_anchor(path: Path, prefix: str) -> _Anchor | None:
    try:
        with path.open("rb") as fh:
            line = fh.readline(16385)
        if len(line) > 16384:
            return None
        url = urlsplit(line.decode("utf-8-sig").strip())
        if url.scheme not in ("", "http", "https"):
            return None
        route = url.path.removeprefix(prefix) if prefix and url.path.startswith(prefix + "/dl") else url.path
        match = re.fullmatch(r"/dl2?/([a-zA-Z0-9_-]+)/(.+)", route)
        if not match:
            return None
        drive = resolve_dl2_drive_key(match[1])
        clean = normalize_dl2_path(match[2])
        params = parse_qs(url.query, keep_blank_values=True, max_num_fields=32)
        if any(len(v) != 1 for v in params.values()):
            return None
        q = {k: v[0] for k, v in params.items()}
        aid, size = int(q.get("aid", 0)), int(q.get("sz", 0))
        fid = sanitize_dl2_anchor_param(q.get("fid")) or ""
        if not 0 <= aid < 2**63 or not 0 <= size < 2**63 or ("fid" in q and not fid):
            return None
        verified = verify_dl2_anchor(
            drive_key=drive, clean_path=clean, fid=fid, account_id=aid, file_size=size,
            pick_code=q.get("pc"), sig=q.get("sig"), url_token=q.get("token"),
        )[-1]
        return _Anchor(drive, "/" + clean, aid, fid, size, verified)
    except (OSError, ValueError, Dl2InvalidPathError) as exc:
        logger.debug("Invalid STRM anchor (%s)", type(exc).__name__)
        return None


def _lookup_batch(anchors: dict[str, _Anchor], types: dict[int, str]) -> dict[str, Key]:
    # Unverified hints can only narrow an exact local drive/path match.
    ids = {(a.aid, a.fid) for a in anchors.values() if a.verified and a.aid}
    scoped = {(a.aid, a.path) for a in anchors.values() if not a.verified and a.aid}
    paths = {a.path for a in anchors.values() if not a.aid}
    filters = []
    if ids:
        filters.append(tuple_(Entry.account_id, Entry.fid).in_(ids))
    if scoped:
        filters.append(tuple_(Entry.account_id, Entry.full_path).in_(scoped))
    if paths:
        filters.append(Entry.full_path.in_(paths))
    if not filters:
        return {}
    by_id, by_path = defaultdict(list), defaultdict(list)
    found, pending = {}, defaultdict(list)
    with session_scope(auto_commit=False) as db:
        stmt = select(Entry.account_id, Entry.fid, Entry.full_path, Entry.drive_type, Entry.size, Entry.content_hash)
        for row in db.execute(stmt.where(Entry.is_dir.is_(False), or_(*filters))):
            by_id[row.account_id, row.fid].append(row)
            by_path[row.full_path].append(row)
        for rel, a in anchors.items():
            rows = by_id[a.aid, a.fid] if a.verified and a.aid else by_path[a.path]
            matches = [r for r in rows if (not a.aid or a.aid == r.account_id)
                       and (not a.fid or a.fid == r.fid)
                       and resolve_dl2_drive_key(r.drive_type or types.get(r.account_id) or (a.drive if a.aid else "")) == a.drive]
            if len(matches) == 1:
                r = matches[0]
                if not r.size or r.size <= 0 or (a.size and a.size != r.size):
                    continue
                sha1 = (r.content_hash or "").lower()
                if _SHA1.fullmatch(sha1):
                    found[rel] = (sha1, r.size)
                elif r.fid:
                    pending[r.account_id, r.fid, r.size].append(rel)
            elif not rows and a.verified and a.aid and a.size:
                pending[a.aid, a.fid, a.size].append(rel)
        if pending:
            # Batch the main SQLite/MySQL CAS index without triggering legacy lazy writes.
            cols = (Cas.account_id, Cas.file_id, Cas.file_size)
            hashes = defaultdict(set)
            for aid, fid, size, sha in db.execute(select(*cols, Cas.sha1).where(tuple_(*cols).in_(list(pending)))):
                hashes[aid, fid, size].add((sha or "").lower())
            for identity, values in hashes.items():
                if len(values) == 1 and _SHA1.fullmatch(sha := next(iter(values))):
                    for rel in pending[identity]:
                        found[rel] = (sha, identity[2])
    return found


def _integer(value):
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value)):
        return int(value)
    raise ValueError("integer")


def _key(item) -> Key:
    sha = item["sha1"].lower()
    size = _integer(item["size"])
    if not _SHA1.fullmatch(sha) or not 0 < size < 2**63:
        raise ValueError("key")
    return sha, size


def _b64(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _signed_payload(item, sha, size):
    kid, encoded = item["kid"], item["payload_b64"]
    message = f"cas-mediainfo-v1:{kid}:{sha}:{size}:{encoded}".encode("ascii")
    Ed25519PublicKey.from_public_bytes(_PUBLIC_KEYS[kid]).verify(_b64(item["sig"]), message)
    return json.loads(_b64(encoded))


def _dimensions(obj):
    w = _integer(obj.get("width", obj.get("Width")))
    h = _integer(obj.get("height", obj.get("Height")))
    if not (16 <= w <= 16384 and 16 <= h <= 16384):
        raise ValueError("resolution")
    return w, h


def _tag(value):
    return value if isinstance(value, str) and _SAFE_TAG.fullmatch(value) else None


def _streams(data, source):
    limits = {"video": 4, "audio": 16, "subtitle": 48}
    arrays = [obj[k] for obj, k in ((source, "MediaStreams"), (data, "MediaStreams"), (data, "streams")) if k in obj]
    split = []
    for kind, cap in limits.items():
        items = data.get(kind + "_streams", [])
        if not isinstance(items, list) or len(items) > cap:
            raise ValueError("tracks")
        split.extend(dict(track, Type=kind) for track in items)
    if split:
        arrays.append(split)
    result = []
    for tracks in arrays:
        if not isinstance(tracks, list) or len(tracks) > 64:
            raise ValueError("streams")
        counts = defaultdict(int)
        clean = []
        for track in tracks:
            kind = track.get("Type", track.get("codec_type", track.get("type", ""))).lower()
            if kind not in limits:
                continue
            counts[kind] += 1
            if counts[kind] > limits[kind]:
                raise ValueError("tracks")
            safe = {"Type": kind.title(), "IsExternal": False}
            for name, lower in (("Codec", "codec"), ("Language", "language")):
                value = _tag(track.get(name, track.get(lower, track.get("codec_name") if name == "Codec" else None)))
                if value:
                    safe[name] = value
            if kind == "video":
                safe["Width"], safe["Height"] = _dimensions(track)
            clean.append(safe)
        if not result:
            result = clean
    return result


def _sanitize(data, size, official):
    sources = data.get("MediaSources", [])
    if not isinstance(sources, list) or len(sources) > 1:
        raise ValueError("sources")
    ms, fmt = sources[0] if sources else {}, data.get("format", {})
    for obj in (data, ms, fmt):
        if not isinstance(obj, dict):
            raise ValueError("invalid media object")
        for name in ("size", "Size"):
            if name in obj and abs(_integer(obj[name]) - size) > max(4096, int(size * 0.001)):
                raise ValueError("size")
    duration = data.get("duration", data.get("duration_sec", fmt.get("duration")))
    if duration is None:
        duration = _integer(ms["RunTimeTicks"]) / 10_000_000
    if isinstance(duration, bool) or not 0.5 <= (duration := float(duration)) <= 259200:
        raise ValueError("duration")
    rate = _integer(data.get("bit_rate", fmt.get("bit_rate", ms.get("Bitrate", ms.get("BitRate")))))
    avg = size * 8.0 / duration
    if not (10_000 <= rate <= 400_000_000 and 0.10 * avg <= rate <= 1.25 * avg):
        raise ValueError("bitrate")
    streams = _streams(data, ms)
    video = next((s for s in streams if s["Type"] == "Video"), None)
    w, h = _dimensions(video) if video else (None, None)
    if any(data.get(k) is not None for k in ("width", "height", "Width", "Height")):
        dims = _dimensions(data)
        if not video:
            w, h = dims
    source = {"Size": size, "Bitrate": rate, "RunTimeTicks": round(duration * 10_000_000),
              "MediaStreams": streams, "IsExternal": False}
    if container := _tag(ms.get("Container", data.get("container", data.get("Container", fmt.get("format_name"))))):
        source["Container"] = container
    return {"source": "pro_signed_sha1_cache" if official else "sha1_ff_cache", "bit_rate": rate,
            "duration": duration, "width": w, "height": h, "MediaSources": [source]}


def validate_and_sanitize_ff_mediainfo(item: dict, requested_keys: set[Key], *, official_pro=False) -> dict | None:
    """Authenticate the exact payload before reading any of its media fields."""
    try:
        sha, size = _key(item)
        if (sha, size) not in requested_keys:
            return None
        data = _signed_payload(item, sha, size) if official_pro else item.get("mediainfo", item.get("payload", item))
        return _sanitize(data, size, official_pro)
    except (InvalidSignature, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError) as exc:
        logger.debug("Rejected ff record (%s)", type(exc).__name__)
        return None


@dataclass(frozen=True, repr=False)
class _Provider:
    url: str
    official: bool
    credential: str


def _providers(config):
    if not config.enabled or config.provider_mode == "off":
        return
    if config.official_pro_enabled and config.provider_mode in ("official_pro", "auto"):
        status = pro_engine_bridge.status()
        cert_id = status.get("cert_id", "")
        if (status["effective_policy"].get("allow_mediainfo_pro_cloud_cache")
                and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cert_id or "")):
            with session_scope(auto_commit=False) as db:
                base = license_runtime.get_effective_license_server_url(db)
            if base.startswith("https://"):
                yield _Provider(base + "/v1/mediainfo/ff", True, cert_id)
    if config.custom_ff_base_url and config.provider_mode in ("custom_only", "auto"):
        base = config.custom_ff_base_url
        yield _Provider(base if urlsplit(base).path.strip("/") else base.rstrip("/") + "/ff",
                        False, config.custom_ff_api_token)


def _check_response(response, **kwargs):
    # Reject redirects before requests can consume their bodies to build Response.next.
    length = response.headers.get("Content-Length")
    if (response.status_code != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            or (length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > _MAX_RESPONSE))):
        response.close()
        raise ValueError("ff HTTP response")


def _post(provider, body, timeout, stop):
    url = _endpoint(provider.url)
    if stop.is_set():
        return []
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if provider.official:
        headers.update(license_runtime.pop_headers(
            license_runtime.ensure_device_keypair(), "POST", urlsplit(url).path, body,
        ))
        headers["X-CAS-Cert-ID"] = provider.credential
    elif provider.credential:
        headers["Authorization"] = "Bearer " + provider.credential
    with requests.Session() as client:
        client.trust_env = False  # no .netrc or inherited Authorization
        with client.post(url, data=body, headers=headers, stream=True, timeout=timeout, allow_redirects=False,
                         hooks={"response": _check_response}) as response:
            _check_response(response)
            buf = bytearray()
            for chunk in response.iter_content(chunk_size=16384):
                if stop.is_set():
                    return []
                if len(buf) + len(chunk) > _MAX_RESPONSE:
                    raise ValueError("ff response too large")
                buf.extend(chunk)
    result = json.loads(buf)
    items = result.get("items") if isinstance(result, dict) else result
    if not isinstance(items, list):
        raise ValueError("ff response schema")
    return items


def _fetch(provider, keys, timeout, control):
    # Construct from scalar pairs only. No STRM, account or ORM objects cross this boundary.
    items = [{"sha1": sha, "size": size} for sha, size in keys]
    if any(type(i["size"]) is not int or _key(i) != (i["sha1"], i["size"]) for i in items):
        raise ValueError("invalid ff request")
    body = json.dumps({"items": items}, separators=(",", ":")).encode("ascii")
    source = "mediainfo_ff_cache:" + hashlib.sha256(provider.url.encode()).hexdigest()[:16]

    def request():
        try:
            return _post(provider, body, timeout, control.event)
        except (ValueError, OSError, ApiError, RecursionError) as exc:
            raise ValueError("ff request failed") from exc

    return control.call(outbound_probe_coordinator.execute, domain="mediainfo_ff_cache", source_key=source,
                        fn=request, single_flight=False)


def _fetch_verified(providers, keys, timeout, control, report):
    missing = set(keys)
    hits = {}
    for provider in providers:
        control.check()
        if not missing:
            break
        requested = missing.copy()
        try:
            records = _fetch(provider, sorted(requested), timeout, control)
        except (CircuitOpenError, ValueError, requests.RequestException) as exc:
            logger.warning("MediaInfo ff lookup failed (%s)", type(exc).__name__)
            report["cache_errors"] += 1
            continue
        for item in records:
            control.check()
            payload = validate_and_sanitize_ff_mediainfo(item, requested, official_pro=provider.official)
            if payload is None or (key := _key(item)) not in missing:
                report["rejected_poisoned"] += 1
                continue
            hits[key] = payload
            missing.remove(key)
    return hits


def try_preprobe_via_sha1_cache(
    strm_root: Path, rels: Sequence[str], *, write_sidecar: bool = True,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Resolve only the changed batch using local identities and verified ff records."""
    result: dict[str, Any] = {"hits": {}, "sidecars_written": 0, "checked": 0}
    if not rels or (cancel_event is not None and cancel_event.is_set()):
        return result
    with session_scope(auto_commit=False) as db:
        config = _read_config(db)
    if not config.enabled or not (providers := list(_providers(config))):
        return result
    with session_scope(auto_commit=False) as db:
        cfg = sync.load_effective_strm_config(db, create_if_missing=False)
        prefix = urlsplit(cfg.get("strm_prefix_url") or "").path.rstrip("/")
        types = dict(db.execute(select(DriveAccount.id, DriveAccount.drive_type)).all())

    from app.services.mediainfo_sync_jobs import _Control

    base = strm_root.resolve()
    control = _Control({"root": "", "dry_run": not write_sidecar})
    if cancel_event is not None:
        control.event = cancel_event
    report = control.report
    token = sync._sync_control.set(control)
    anchors = {}
    try:
        for rel in dict.fromkeys(rels):
            control.check()
            path = base / rel
            if (not path.is_relative_to(base) or path.suffix.lower() != ".strm"
                    or not _eligible(base, rel, True, control, report)):
                continue
            result["checked"] += 1
            if anchor := _read_anchor(path, prefix):
                anchors[rel] = anchor
        control.check()
        found = _lookup_batch(anchors, types)
        files = defaultdict(list)
        for rel, key in found.items():
            files[key].append(rel)
        keys = list(files)
        for start in range(0, len(keys), config.batch_size):
            control.check()
            group = keys[start:start + config.batch_size]
            hits = _fetch_verified(providers, group, config.timeout_sec, control, report)
            for key, payload in hits.items():
                for rel in files[key]:
                    control.check()
                    path = base / rel
                    if not _eligible(base, rel, True, control, report) or _read_anchor(path, prefix) != anchors[rel]:
                        continue
                    if write_sidecar:
                        sidecar = sync._mediainfo_sidecar_path(path)
                        complete = sync._inspect_existing_sidecar(sidecar, strm_root_resolved=base)[1]
                        if not complete or path.stat().st_mtime_ns > sidecar.stat().st_mtime_ns:
                            control.check()
                            if not sync._write_sidecar(sidecar, payload, base, report):
                                continue
                            result["sidecars_written"] += 1
                    result["hits"][rel] = payload
    except CancelledError:
        logger.debug("MediaInfo ff preprobe cancelled")
    except (CircuitOpenError, requests.RequestException, TimeoutError, ConnectionError, FileNotFoundError) as exc:
        logger.warning("MediaInfo ff preprobe interrupted error=%s checked=%d", type(exc).__name__, result["checked"])
    finally:
        sync._sync_control.reset(token)
    return result


def _candidates(base, scope):
    rels = set()
    for sub in scope.local_roots(base):
        path = local_scope_path(base, sub)
        rels.update((path / rel).relative_to(base).as_posix() for rel in sync.local_strm_paths(path))
    return sorted(rels)


def _eligible(base, rel, overwrite, control, report):
    path = base / rel
    sidecar = sync._mediainfo_sidecar_path(path)
    try:
        if not path.is_file() or path.is_symlink() or path.resolve() != path or sidecar.is_symlink():
            return False
        if not overwrite and sync._inspect_existing_sidecar(sidecar, strm_root_resolved=base)[1]:
            report["skipped_existing"] += 1
            control.handled.add(rel)
            return False
    except (OSError, RuntimeError) as exc:
        logger.debug("Skipping inaccessible STRM (%s)", type(exc).__name__)
        return False
    return True


def _apply_hit(base, rel, anchor, prefix, payload, control, report, overwrite, dry_run):
    path = base / rel
    if not _eligible(base, rel, overwrite, control, report) or _read_anchor(path, prefix) != anchor:
        return
    sidecar = sync._mediainfo_sidecar_path(path)
    exists = sidecar.exists()
    report["ff_cache_hits"] += 1
    if dry_run:
        action = "overwrite" if exists else "create"
        report["would_" + action] += 1
        if len(report["planned_samples"]) < 15:
            report["planned_samples"].append({"path": rel, "action": action, "source": payload["source"]})
    elif sync._write_sidecar(sidecar, payload, base, report):
        report["written"] += 1
        report["created"] += int(not exists)
    else:
        control.check()
        return
    control.handled.add(rel)


def sync_from_sha1_cache(*, root, overwrite, dry_run, control, report, use_emby_sync):
    with session_scope(auto_commit=False) as db:
        config = _read_config(db)
    providers = list(_providers(config))
    if not providers and use_emby_sync and not config.local_head_probe_enabled:
        return
    with session_scope(auto_commit=False) as db:
        cfg = sync.load_effective_strm_config(db, create_if_missing=False)
        scope = LibraryScope(db, cfg, root)
        base = Path(cfg.get("strm_root_dir") or "/strm")
        prefix = urlsplit(cfg.get("strm_prefix_url") or "").path.rstrip("/")
    base = base.resolve()
    rels = _candidates(base, scope)
    total = len(rels)
    report.update(sync._empty_sync_result(ok=True, dry_run=dry_run, strm_root=base, root=root,
                                          total_strm=total, unmatched_strm=total, message=""))
    control.publish("sha1", 1)
    if not providers and not config.local_head_probe_enabled:
        report.update(ok=False, message="没有可用的 MediaInfo 缓存服务")
        return
    weight = 65 if use_emby_sync else 97
    if config.local_head_probe_enabled:
        weight //= 2
    for start in range(0, total if providers else 0, 500):
        batch = rels[start:start + 500]
        anchors = {}
        for rel in batch:
            control.check()
            if _eligible(base, rel, overwrite, control, report):
                if anchor := _read_anchor(base / rel, prefix):
                    anchors[rel] = anchor
                else:
                    report["skipped_no_sha1"] += 1
        found = _lookup_batch(anchors, scope.types) if anchors else {}
        report["skipped_no_sha1"] += len(anchors) - len(found)
        report["sha1_matched"] += len(found)
        files = defaultdict(list)
        for rel, key in found.items():
            files[key].append(rel)
        keys = list(files)
        control.publish("sha1", 1 + start * weight // total)
        for i in range(0, len(keys), config.batch_size):
            control.check()
            group = keys[i:i + config.batch_size]
            hits = _fetch_verified(providers, group, config.timeout_sec, control, report)
            for key, payload in hits.items():
                for rel in files[key]:
                    control.check()
                    _apply_hit(base, rel, anchors[rel], prefix, payload, control, report, overwrite, dry_run)
            done = start + len(batch) * (i + len(group)) // len(keys)
            control.publish("ff", 1 + done * weight // total)
        control.publish("ff", 1 + (start + len(batch)) * weight // total)
    if config.local_head_probe_enabled:
        from app.services.mediainfo_head_fallback import run_head_fallback

        run_head_fallback(config, base, rels, prefix, scope.types, control, report, overwrite, dry_run,
                          start=1 + weight if providers else 1, end=66 if use_emby_sync else 98)
