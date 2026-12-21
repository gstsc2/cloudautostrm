"""Bounded media metadata and companion subtitle hints. Never download a full file."""
from __future__ import annotations

import codecs
from dataclasses import dataclass, field
import logging
import math
from pathlib import PurePosixPath
import re
import struct
import time
from urllib.parse import urljoin, urlsplit

import requests
from sqlalchemy import select

from app.core.net_safety import is_same_origin, validate_outbound_url
from app.core.playback_contract import resolve_dl2_drive_key
from app.db.session import session_scope, worker_read_session
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Entry
from app.services import core_client
from app.services.dl302_settings import _load_drive_account_config

logger = logging.getLogger(__name__)
HEAD_BYTES = 64 * 1024
SUBTITLE_BYTES = 16 * 1024
_REDIRECT = (301, 302, 303, 307, 308)
_SECRETS = {"authorization", "cookie", "proxy-authorization", "host"}


@dataclass(slots=True)
class HeadProbeResult:
    ok: bool = False
    container: str = ""
    duration_sec: float | None = None
    video: dict = field(default_factory=dict)
    audio: list[dict] = field(default_factory=list)
    track_langs: list[str] = field(default_factory=list)
    embedded_title: str = ""
    subtitle_sample: list[str] = field(default_factory=list)
    error: str | None = None
    subtitle_tracks: list[dict] = field(default_factory=list)


class _RangeSession(requests.Session):
    def resolve_redirects(self, *args, **kwargs):
        # requests builds Response.next even with redirects disabled and may drain the body.
        # Only the validated loop below is allowed to process Location.
        return iter(())


def _read_range(response, limit):
    if response.status_code not in (200, 206):
        return None, f"HTTP {response.status_code}"
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        return None, "unexpected encoding"
    if response.status_code == 206:
        match = re.fullmatch(r"bytes 0-([0-9]{1,19})/([0-9]{1,19}|\*)",
                             response.headers.get("Content-Range", ""), re.I)
        if not match:
            return None, "invalid Content-Range"
        length = int(match[1]) + 1
        if length > limit or (match[2] != "*" and int(match[2]) < length):
            return None, "out of bounds Content-Range"
        if int(response.headers.get("Content-Length", length)) != length:
            return None, "inconsistent Content-Length"
        limit = length
    buf = bytearray()
    for chunk in response.iter_content(chunk_size=min(16384, limit)):
        buf.extend(memoryview(chunk)[:limit - len(buf)])
        if len(buf) == limit:
            break
    if response.status_code == 206 and len(buf) != limit:
        return None, "incomplete Range"
    return bytes(buf), None


def safe_range_fetch(url, *, headers, max_bytes, proxies=None, timeout=15.0, max_redirects=5) -> tuple[bytes | None, str | None]:
    if max_bytes <= 0:
        return None, "invalid byte limit"
    current = url
    outgoing = {k: v for k, v in (headers or {}).items() if k.lower() not in {"range", "accept-encoding", "host"}}
    outgoing.update({"Range": f"bytes=0-{max_bytes - 1}", "Accept-Encoding": "identity"})
    try:
        for hop in range(max_redirects + 1):
            if urlsplit(current).username is not None or "\\" in current:
                return None, "invalid target"
            validate_outbound_url(current, resolve_dns=True, allow_private_networks=False, allow_loopback=False)
            # Fresh cookie jar on every hop. Never load .netrc or inherit ambient proxies.
            with _RangeSession() as client:
                client.trust_env = False
                response = client.get(current, headers=outgoing, stream=True, timeout=timeout, proxies=proxies,
                                      allow_redirects=False)
                try:
                    if response.status_code not in _REDIRECT:
                        return _read_range(response, max_bytes)
                    location = response.headers.get("Location", "").strip()
                    if not location or hop == max_redirects:
                        return None, "invalid redirect"
                    target = urljoin(current, location)
                    if not is_same_origin(current, target):
                        outgoing = {k: v for k, v in outgoing.items() if k.lower() not in _SECRETS}
                    current = target
                finally:
                    response.close()
    except (ValueError, OSError, requests.RequestException) as exc:
        return None, type(exc).__name__
    return None, "redirect limit"


class _Budget:
    def __init__(self):
        self.deadline = time.monotonic() + 0.2
        self.remaining = 2048

    def check(self, depth):
        self.remaining -= 1
        if depth > 8 or self.remaining < 0 or time.monotonic() > self.deadline:
            raise ValueError("parse budget exceeded")


def _text(value):
    return bytes(value[:1024]).decode("utf-8", "replace").strip("\0 \t\r\n")[:255]


def _uint(value):
    if not 1 <= len(value) <= 8:
        raise ValueError("invalid integer")
    return int.from_bytes(value, "big")


def _vint(data, offset, *, identifier=False):
    if offset >= len(data) or not data[offset]:
        raise ValueError("invalid vint")
    width = 9 - data[offset].bit_length()
    end = offset + width
    if (identifier and width > 4) or end > len(data):
        raise ValueError("incomplete vint")
    value = _uint(data[offset:end])
    if not identifier:
        mask = (1 << (7 * width)) - 1
        value &= mask
        if value == mask:
            value = None
    return value, end


def _elements(data, budget, depth):
    pos = 0
    while pos < len(data):
        budget.check(depth)
        tag, pos = _vint(data, pos, identifier=True)
        size, pos = _vint(data, pos)
        if size is None or size > len(data) - pos:
            # A Segment wraps the entire movie, often with unknown length.
            if tag == 0x18538067 and depth == 0 and (size is None or len(data) == HEAD_BYTES):
                size = len(data) - pos
            elif tag == 0x1F43B675 and depth == 1:
                return  # first media cluster
            else:
                raise ValueError("invalid EBML length")
        yield tag, data[pos:pos + size]
        pos += size


def _track(out, track, kind):
    lang = track.get("language")
    if lang and lang not in out.track_langs:
        out.track_langs.append(lang)
    if kind == 1 and not out.video:
        out.video = track
    elif kind == 2 and len(out.audio) < 16:
        out.audio.append(track)
    elif kind == 17 and len(out.subtitle_tracks) < 48:
        out.subtitle_tracks.append(track)


def _mkv_track(data, budget, out):
    kind, track = 0, {}
    for tag, value in _elements(data, budget, 3):
        if tag == 0x83:
            kind = _uint(value)
        elif tag == 0x86:
            track["codec"] = _text(value)
        elif tag in (0x22B59C, 0x22B59D):
            track["language"] = _text(value)
        elif tag == 0x536E:
            track["name"] = _text(value)
        elif tag == 0xE0:
            for field_id, number in _elements(value, budget, 4):
                if field_id in (0xB0, 0xBA):
                    track["width" if field_id == 0xB0 else "height"] = _uint(number)
    _track(out, track, kind)


def _matroska(data, budget, out):
    out.container = "mkv"
    scale, duration = 1_000_000, 0
    for tag, block in _elements(data, budget, 0):
        if tag == 0x1A45DFA3:
            for code, raw in _elements(block, budget, 1):
                if code == 0x4282 and _text(raw).lower() == "webm":
                    out.container = "webm"
        elif tag == 0x18538067:
            for code, raw in _elements(block, budget, 1):
                if code == 0x1549A966:
                    for key, value in _elements(raw, budget, 2):
                        if key == 0x2AD7B1:
                            scale = _uint(value)
                        elif key == 0x4489:
                            duration = struct.unpack(">f" if len(value) == 4 else ">d", value)[0]
                        elif key == 0x7BA9:
                            out.embedded_title = _text(value)
                elif code == 0x1654AE6B:
                    for key, value in _elements(raw, budget, 2):
                        if key == 0xAE:
                            _mkv_track(value, budget, out)
                elif code == 0x1F43B675:
                    break
            break
    seconds = duration * scale / 1_000_000_000
    if math.isfinite(seconds) and seconds > 0:
        out.duration_sec = seconds


def _boxes(data, budget, depth, clipped=False):
    pos = 0
    while pos + 8 <= len(data):
        budget.check(depth)
        size, tag = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            if pos + 16 > len(data):
                return
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif not size:
            size = len(data) - pos
        end = pos + size
        if size < header:
            raise ValueError("invalid box size")
        if end > len(data):
            # Only bounded container prefixes may be traversed. Never read truncated fields.
            if not clipped:
                raise ValueError("truncated box")
            if tag not in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
                return
        yield tag, data[pos + header:end], end > len(data)
        pos = end


def _mp4_track(data, budget, depth, clipped, track):
    for tag, raw, partial in _boxes(data, budget, depth, clipped):
        if tag in (b"mdia", b"minf", b"stbl"):
            _mp4_track(raw, budget, depth + 1, partial, track)
        elif tag == b"tkhd" and len(raw) >= 84:
            version = raw[0]
            if version in (0, 1) and len(raw) >= (96 if version else 84):
                w, h = struct.unpack_from(">II", raw, 88 if version else 76)
                if w and h:
                    track.update(width=w >> 16, height=h >> 16)
        elif tag == b"hdlr" and len(raw) >= 12:
            track["handler"] = bytes(raw[8:12])
        elif tag == b"stsd" and len(raw) >= 16:
            count, size, codec = struct.unpack_from(">II4s", raw, 4)
            if count and 8 <= size <= len(raw) - 8 and re.fullmatch(rb"[A-Za-z0-9 ._-]{4}", codec):
                track["codec"] = codec.decode("ascii").strip()
        elif tag == b"mdhd" and len(raw) >= 24:
            offset = 32 if raw[0] == 1 else 20
            if len(raw) >= offset + 2:
                bits = struct.unpack_from(">H", raw, offset)[0]
                lang = "".join(chr(96 + ((bits >> shift) & 31)) for shift in (10, 5, 0))
                if re.fullmatch("[a-z]{3}", lang):
                    track["language"] = lang


def _mp4(data, budget, out):
    for kind, box, clipped in _boxes(data, budget, 0, len(data) == HEAD_BYTES):
        if kind == b"ftyp" and len(box) >= 4:
            out.container = "mov" if box[:4] == b"qt  " else "mp4"
        elif kind == b"mdat":
            break
        elif kind == b"moov" and out.container:
            for tag, raw, partial in _boxes(box, budget, 1, clipped):
                if tag == b"mvhd" and len(raw) >= 20 and raw[0] in (0, 1) and len(raw) >= (32 if raw[0] else 20):
                    scale, ticks = (struct.unpack_from(">IQ", raw, 20) if raw[0]
                                    else struct.unpack_from(">II", raw, 12))
                    if scale and ticks and ticks != (2**(64 if raw[0] else 32) - 1):
                        out.duration_sec = ticks / scale
                elif tag == b"trak":
                    track = {}
                    _mp4_track(raw, budget, 2, partial, track)
                    handler = track.pop("handler", None)
                    kind_id = {b"vide": 1, b"soun": 2, b"subt": 17, b"sbtl": 17}.get(handler)
                    _track(out, track, kind_id or (1 if "width" in track else 0))
            return
    raise ValueError("missing faststart moov")


def parse_head(data: bytes) -> HeadProbeResult:
    view = memoryview(data)[:HEAD_BYTES]
    out = HeadProbeResult()
    budget = _Budget()
    try:
        if view[:4] == b"\x1aE\xdf\xa3":
            _matroska(view, budget, out)
        elif view[4:8] == b"ftyp":
            _mp4(view, budget, out)
        if not (out.video or out.audio or out.embedded_title or out.duration_sec):
            return HeadProbeResult(error="no metadata")
        out.ok = True
        return out
    except (ValueError, struct.error, OverflowError) as exc:
        logger.debug("Invalid media header (%s)", type(exc).__name__)
        return HeadProbeResult(error="invalid header")


def sample_subtitle(data: bytes) -> list[str]:
    data = data[:SUBTITLE_BYTES]
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        text = data.decode("utf-32", "replace")
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", "replace")
    else:
        try:
            # A Range boundary may split the last UTF-8 character.
            text = codecs.getincrementaldecoder("utf-8-sig")().decode(data, final=False)
        except UnicodeDecodeError:
            text = data.decode("gb18030", "replace")
    lines = []
    ass = "[Events]" in text or "Dialogue:" in text
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Dialogue:"):
            line = line.split(",", 9)[-1]
        elif ass or "-->" in line or line.isdigit() or line.startswith(("WEBVTT", "NOTE", "STYLE")):
            continue
        line = re.sub(r"\{[^{}]*\}|<[^<>]*>", "", line)
        line = re.sub(r"\\[Nnh]", " ", line).strip()
        if line:
            lines.append(line[:200])
        if len(lines) == 20:
            break
    return lines


def account_proxies(db, account_id):
    if db is None:
        with session_scope(auto_commit=False) as session:
            return account_proxies(session, account_id)
    with worker_read_session(db) as read:
        account = read.get(DriveAccount, account_id) if account_id else None
        if not account:
            return None
        return BaseCloudDriveAdapter.build_proxy_dict_from_url(_load_drive_account_config(account).get("proxy_url"))


def _fetch_path(db, account_id, drive_type, path, limit, proxies):
    resolved = core_client.resolve_direct_link(
        resolve_dl2_drive_key(drive_type), "/" + path.lstrip("/"), db=db,
        strict_account_id=account_id or None, already_decoded=True,
    )
    headers = dict(resolved.get("headers") or resolved.get("upstream_headers") or ())
    return safe_range_fetch(resolved["url"], headers=headers, max_bytes=limit, proxies=proxies)


def _companion(db, account_id, path):
    if db is None:
        with session_scope(auto_commit=False) as session:
            return _companion(session, account_id, path)
    video = PurePosixPath(path)
    prefix = str(video.with_suffix("")) + "."
    paths = db.scalars(select(Entry.full_path).where(
        Entry.account_id == account_id, Entry.is_dir.is_(False), Entry.full_path.startswith(prefix, autoescape=True),
    ).order_by(Entry.full_path).limit(64))
    for name in paths:
        other = PurePosixPath(name)
        if (other.parent == video.parent and name.startswith(prefix)
                and other.suffix.lower() in {".srt", ".ass", ".ssa", ".vtt"}):
            return name
    return None


def probe_head(db, *, account_id, drive_type, rel_path, include_subtitles=True) -> HeadProbeResult:
    path = "/" + rel_path.lstrip("/")
    try:
        proxies = account_proxies(db, account_id)
        data, error = _fetch_path(db, account_id, drive_type, path, HEAD_BYTES, proxies)
        if error or not data:
            return HeadProbeResult(error=error or "empty response")
        result = parse_head(data)
    except Exception as exc:
        logger.warning("Media header unavailable (%s)", type(exc).__name__)
        return HeadProbeResult(error=type(exc).__name__)
    if include_subtitles and account_id and result.ok:
        try:
            if subtitle := _companion(db, account_id, path):
                sample, _ = _fetch_path(db, account_id, drive_type, subtitle, SUBTITLE_BYTES, proxies)
                if sample:
                    result.subtitle_sample = sample_subtitle(sample)
        except Exception as exc:
            logger.debug("Subtitle unavailable (%s)", type(exc).__name__)
    return result
