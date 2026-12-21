"""v2.37.13: 从已启用的 Emby 媒体库一键同步/补齐本地 .strm 同目录的 *-mediainfo.json 侧车文件。

设计原则：
1. 默认模式（probe_missing=False）严格零网盘流量：仅读取 Emby 已入库条目的 MediaSources/MediaStreams，
   将分辨率、真实码率、时长与内嵌字幕轨原子写入 `<stem>-mediainfo.json`；
2. 对 Emby 尚未探测的条目，明确统计并透出 `unprobed_in_emby` 与样本路径，绝不伪造数据或静默跳过；
3. 当用户显式开启 `probe_missing=True` 时，按 1.5s 间隔、单次上限（默认 15、最高 30）调用 Emby
   `POST /emby/Items/{id}/PlaybackInfo` 触发 Emby 低频探测并回写侧车文件，保护网盘账号不触发风控；
4. 所有写入路径严格校验落于 `strm_root` 内部，防止路径穿越；写入时脱敏去掉内部路径/凭据字段。
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Sequence

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within, mask_secrets, validate_outbound_url
from app.core.path_utils import ensure_world_readable_dir, ensure_world_readable_file
from app.core.playback_contract import (
    DEFAULT_PLAYBACK_FIRST_PLAY_CONFIG,
    is_hard_policy_block_error,
    normalize_playback_first_play_config,
    set_dl2_prewarm_runtime_cache,
)
from app.core.settings import get_settings
from app.models.media_post import ExternalMediaTarget
from app.models.system_config import SystemConfig
from app.services import operation_logs
from app.services.dl302_strm import load_effective_strm_config, truncate_component_utf8
from app.services.emby_drift import (
    EmbyItems,
    StrmMatches,
    build_strict_strm_match_index,
    incomplete_message,
    library_result,
    local_strm_paths,
    read_emby_pages,
    read_summary,
    select_emby_source,
    text,
)
from app.services.library_health_rules import LibraryScope, local_scope_path, normalize_library_root

logger = logging.getLogger(__name__)

_ITEM_TYPES = "Movie,Episode"
_PROBE_INTERVAL_SECONDS = 1.5
PLAYBACK_FIRST_PLAY_CONFIG_KEY = "playback_first_play_config"
_PREPROBE_LOCK = threading.Lock()
_sync_control = ContextVar("mediainfo_sync_control", default=None)
_GENERIC_SEASON_DIR_RE = re.compile(
    r"^(?:season[\s._-]*\d*|s\d{1,3}|specials?|sp|ova|oad|extras?|第[0-9一二三四五六七八九十百]+季|特别篇|番外)$",
    re.IGNORECASE,
)
_QUALITY_DIR_RE = re.compile(
    r"^(?:(?:360p|480p|576p|720p|1080[pi]?|1440p|2160p?|4320p?|[248]k|[uf]?hd|sd|blu[ ._-]?ray|"
    r"bd(?:rip|mv)?|web(?:[ ._-]?(?:dl|rip))?|hdtv|dvd(?:rip)?|hdr(?:10\+?)?|sdr|remux|dv|dolby[ ._-]?vision|"
    r"hevc|avc|av1|[hx][ ._-]?26[45]|vp9|(?:8|10|12)bit|aac|dts|atmos|高清|超清|原盘)[\s._+-]*)+$",
    re.IGNORECASE,
)
_EPISODE_FILE_RE = re.compile(r"(?:^|[\s._\-\[\(])(?:s\d{1,2}e\d{1,3}|ep?\d{1,3}|第\d{1,3}集)(?:$|[\s._\-\]\)])", re.IGNORECASE)
_TITLE_NOISE_TAG_RE = re.compile(r"\{[^}]*\}|\[[^\]]*\]|【[^】]*】|\(\s*(?:19|20)\d{2}\s*\)|（\s*(?:19|20)\d{2}\s*）")
_NAME_MAX_BYTES = 255
_FAIL_BACKOFF_THRESHOLD = 3
_FAIL_BACKOFF_COOLDOWN_SECONDS = 7 * 86400
_FAIL_BACKOFF_MAX_ENTRIES = 10000
_FAIL_BACKOFF_LOCK = threading.Lock()


def _mediainfo_sidecar_path(strm_file: Path) -> Path:
    return strm_file.with_name(truncate_component_utf8(f"{strm_file.stem}-mediainfo.json", max_bytes=_NAME_MAX_BYTES))


def _backoff_store_path() -> Path:
    return Path(get_settings().resolved_app_data_dir) / "cache" / "mediainfo_fail_backoff.json"


def _strm_rel_hash(rel_path: str) -> str:
    norm = str(rel_path or "").replace("\\", "/").lstrip("/")
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()


def _get_strm_mtime_ns(strm_file: Path) -> int:
    try:
        return int(strm_file.stat().st_mtime_ns)
    except OSError as exc:
        logger.debug("stat mtime_ns skipped path=%s err=%s", strm_file, exc)
        return 0


def _load_fail_backoff_map() -> dict[str, dict[str, Any]]:
    path = _backoff_store_path()
    with _FAIL_BACKOFF_LOCK:
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug("load mediainfo_fail_backoff.json skipped: %s", exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, dict):
                try:
                    out[k] = {
                        "fail_count": int(v.get("fail_count") or 0),
                        "next_retry_at": float(v.get("next_retry_at") or 0.0),
                        "mtime_ns": int(v.get("mtime_ns") or 0),
                    }
                except (TypeError, ValueError) as exc:
                    logger.debug("skip corrupt mediainfo_fail_backoff entry key=%s err=%s", k[:16], exc)
                    continue
        return out


def _save_fail_backoff_map(data: dict[str, dict[str, Any]]) -> None:
    path = _backoff_store_path()
    with _FAIL_BACKOFF_LOCK:
        trimmed = dict(data)
        if len(trimmed) > _FAIL_BACKOFF_MAX_ENTRIES:
            ordered_keys = sorted(
                trimmed.keys(),
                key=lambda k: float(trimmed[k].get("next_retry_at") or 0.0),
            )
            for k in ordered_keys[: len(trimmed) - _FAIL_BACKOFF_MAX_ENTRIES]:
                trimmed.pop(k, None)
        ensure_world_readable_dir(path.parent)
        tmp_path = path.with_name(f".strmtmp.{secrets.token_hex(6)}")
        payload = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp_path), flags, 0o644)
        try:
            ensure_world_readable_file(fd)
            fp = os.fdopen(fd, "w", encoding="utf-8")
            fd = -1
            with fp as fh:
                fh.write(payload)
            os.replace(tmp_path, path)
        except Exception:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError as close_exc:
                    logger.debug("_save_fail_backoff_map close fd failed: %s", close_exc)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as rm_exc:
                logger.debug("_save_fail_backoff_map cleanup tmp failed: %s", rm_exc)
            raise


def reset_mediainfo_fail_backoff(*, rel_paths: Sequence[str] | None = None) -> int:
    """清除全部或指定 STRM 条目的 MediaInfo 失败退避记录（供人工重扫或单测复位）。"""
    if rel_paths is None:
        current = _load_fail_backoff_map()
        cnt = len(current)
        if cnt:
            _save_fail_backoff_map({})
        return cnt
    current = _load_fail_backoff_map()
    removed = 0
    for rp in rel_paths:
        if current.pop(_strm_rel_hash(rp), None) is not None:
            removed += 1
    if removed:
        _save_fail_backoff_map(current)
    return removed


def _is_entry_backed_off(
    backoff_map: dict[str, dict[str, Any]],
    rel_path: str,
    mtime_ns: int,
    *,
    now_ts: float,
    force: bool = False,
) -> tuple[bool, bool]:
    """返回 `(should_skip, map_dirty)`。"""
    h = _strm_rel_hash(rel_path)
    entry = backoff_map.get(h)
    if entry is None:
        return False, False
    if force:
        backoff_map.pop(h, None)
        return False, True
    prev_mtime = int(entry.get("mtime_ns") or 0)
    if mtime_ns > 0 and prev_mtime != mtime_ns:
        backoff_map.pop(h, None)
        return False, True
    if (
        int(entry.get("fail_count") or 0) >= _FAIL_BACKOFF_THRESHOLD
        and float(entry.get("next_retry_at") or 0.0) > now_ts
    ):
        return True, False
    return False, False


def _record_probe_backoff_outcome(
    backoff_map: dict[str, dict[str, Any]],
    rel_path: str,
    mtime_ns: int,
    *,
    success: bool,
    now_ts: float,
) -> bool:
    """更新单条目失败计数（连续 3 次失败冷却 7 天，成功即复位）；返回 `map_dirty`。"""
    h = _strm_rel_hash(rel_path)
    if success:
        return backoff_map.pop(h, None) is not None
    prev = backoff_map.get(h)
    if prev is not None and mtime_ns > 0 and int(prev.get("mtime_ns") or 0) != mtime_ns:
        prev_cnt = 0
    else:
        prev_cnt = int((prev or {}).get("fail_count") or 0)
    new_cnt = prev_cnt + 1
    next_retry = (
        float(now_ts + _FAIL_BACKOFF_COOLDOWN_SECONDS)
        if new_cnt >= _FAIL_BACKOFF_THRESHOLD
        else 0.0
    )
    backoff_map[h] = {
        "fail_count": new_cnt,
        "next_retry_at": next_retry,
        "mtime_ns": int(mtime_ns or 0),
    }
    return True


def load_playback_first_play_config(db: Session) -> dict[str, Any]:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == PLAYBACK_FIRST_PLAY_CONFIG_KEY)
    ).scalar_one_or_none()
    if row is None or not str(row.config_json or "").strip():
        return dict(DEFAULT_PLAYBACK_FIRST_PLAY_CONFIG)
    try:
        parsed = json.loads(row.config_json)
    except (TypeError, ValueError) as exc:
        logger.debug("load_playback_first_play_config invalid json: %s", exc)
        return dict(DEFAULT_PLAYBACK_FIRST_PLAY_CONFIG)
    return normalize_playback_first_play_config(parsed, strict=False)


def save_playback_first_play_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    current = load_playback_first_play_config(db)
    merged = {**current, **(payload if isinstance(payload, dict) else {})}
    normalized = normalize_playback_first_play_config(merged, strict=True)
    serialized = json.dumps(normalized, ensure_ascii=False)
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == PLAYBACK_FIRST_PLAY_CONFIG_KEY)
    ).scalar_one_or_none()
    if row is None:
        db.add(SystemConfig(config_key=PLAYBACK_FIRST_PLAY_CONFIG_KEY, config_json=serialized))
    else:
        row.config_json = serialized
    db.flush()
    set_dl2_prewarm_runtime_cache(bool(normalized.get("dl2_prewarm_enabled", False)))
    return normalized


def _build_media_server_auth_headers(token: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    tok = str(token or "").strip()
    headers: dict[str, str] = {}
    if tok:
        headers["X-Emby-Token"] = tok
        headers["Authorization"] = f'MediaBrowser Token="{tok}"'
    if extra:
        headers.update(extra)
    return headers


def _emby_or_jellyfin_request(
    method: str,
    base_url: str,
    sub_path: str,
    *,
    token: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    timeout: tuple[float, float] | float = (8, 15),
) -> requests.Response:
    """Emby + Jellyfin 双兼容请求封装：优先请求 `/emby{sub_path}`，遇 404 自动回退 `{sub_path}`，双带鉴权头。"""
    base = str(base_url or "").strip().rstrip("/")
    path_part = "/" + str(sub_path or "").strip().lstrip("/")
    headers = _build_media_server_auth_headers(token)

    candidates: list[str] = []
    if base.lower().endswith("/emby"):
        candidates.append(f"{base}{path_part}")
        stripped = base[:-5].rstrip("/")
        if stripped:
            candidates.append(f"{stripped}{path_part}")
    else:
        candidates.append(f"{base}/emby{path_part}")
        candidates.append(f"{base}{path_part}")

    last_resp: requests.Response | None = None
    verb = str(method or "GET").strip().upper()
    for idx, full_url in enumerate(candidates):
        control = _sync_control.get()
        request = control.request if control else requests.request
        resp = request(
            verb,
            full_url,
            params=params,
            json=json_body,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        last_resp = resp
        if resp.status_code != 404 or idx == len(candidates) - 1:
            return resp
    assert last_resp is not None
    return last_resp


def _try_int_pos(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(float(val))
        return iv if iv > 0 else None
    except (TypeError, ValueError) as exc:
        logger.debug("parse positive int failed (%r): %s", val, exc)
        return None


def _try_float_pos(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
        return fv if fv > 0 else None
    except (TypeError, ValueError) as exc:
        logger.debug("parse positive float failed (%r): %s", val, exc)
        return None


def _emby_items_with_media_sources(
    url: str,
    token: str,
    library_id: str | None,
    timeout: int,
    *,
    user_id: str | None = None,
    names: set[str] | None = None,
) -> EmbyItems:
    sub_path = f"/Users/{user_id}/Items" if user_id else "/Items"

    def fetch(start: int, limit: int) -> Any:
        params: dict[str, Any] = {
            "Recursive": "true",
            "IncludeItemTypes": _ITEM_TYPES,
            "Fields": "Path,MediaSources,MediaStreams",
            "EnableImages": "false",
            "Limit": limit,
            "StartIndex": start,
        }
        if library_id:
            params["ParentId"] = library_id
        resp = _emby_or_jellyfin_request(
            "GET",
            url,
            sub_path,
            token=token,
            params=params,
            timeout=(min(8, timeout), timeout),
        )
        resp.raise_for_status()
        return resp.json()

    return read_emby_pages(fetch, names=names)


def _emby_pick_admin_user_id(url: str, token: str, timeout: int) -> str | None:
    resp = _emby_or_jellyfin_request(
        "GET",
        url,
        "/Users",
        token=token,
        timeout=(min(8, timeout), timeout),
    )
    status_code = int(getattr(resp, "status_code", 200) or 200)
    if status_code in (401, 403):
        # A-M2: 非管理员 API Token 访问 /Users 遇 401/403 时，回退 GET /Users/Me 读取当前用户 Id
        r_me = _emby_or_jellyfin_request(
            "GET",
            url,
            "/Users/Me",
            token=token,
            timeout=(min(8, timeout), timeout),
        )
        r_me.raise_for_status()
        me_data = r_me.json() if r_me.text else {}
        if isinstance(me_data, dict):
            uid = text(me_data.get("Id"))
            if uid:
                return uid
        return None
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list) or not rows:
        return None
    for u in rows:
        if isinstance(u, dict) and isinstance(u.get("Policy"), dict) and u["Policy"].get("IsAdministrator"):
            uid = text(u.get("Id"))
            if uid:
                return uid
    for u in rows:
        if isinstance(u, dict):
            uid = text(u.get("Id"))
            if uid:
                return uid
    return None


def _has_real_media_source_info(sources: list[dict[str, Any]]) -> bool:
    for s in sources:
        if not isinstance(s, dict):
            continue
        raw_streams = s.get("MediaStreams")
        if isinstance(raw_streams, list) and any(isinstance(st, dict) for st in raw_streams):
            return True
        if _try_float_pos(s.get("Bitrate")) is not None:
            return True
        if _try_float_pos(s.get("RunTimeTicks")) is not None:
            return True
    return False


def _emby_probe_item_media_sources(
    url: str,
    token: str,
    user_id: str,
    item_id: str,
    timeout: int,
) -> list[dict[str, Any]]:
    resp = _emby_or_jellyfin_request(
        "POST",
        url,
        f"/Items/{item_id}/PlaybackInfo",
        token=token,
        params={"UserId": user_id},
        json_body={
            "AutoOpenLiveStream": False,
            "IsPlayback": False,
            "EnableDirectPlay": True,
            "EnableDirectStream": True,
            "EnableTranscoding": False,
        },
        timeout=(min(8, timeout), max(timeout, 25)),
    )
    resp.raise_for_status()
    payload = resp.json() if resp.text else {}
    sources = payload.get("MediaSources") if isinstance(payload, dict) else None
    valid_sources = [s for s in sources if isinstance(s, dict)] if isinstance(sources, list) else []
    if valid_sources and _has_real_media_source_info(valid_sources):
        return valid_sources

    # 部分 Emby / Jellyfin 版本 PlaybackInfo 仅返回空壳源，需回查条目详情取更新后的 MediaSources
    r2 = _emby_or_jellyfin_request(
        "GET",
        url,
        f"/Users/{user_id}/Items/{item_id}",
        token=token,
        params={"Fields": "MediaSources,MediaStreams"},
        timeout=(min(8, timeout), timeout),
    )
    r2.raise_for_status()
    d2 = r2.json() if r2.text else {}
    s2 = d2.get("MediaSources") if isinstance(d2, dict) else None
    if isinstance(s2, list):
        return [s for s in s2 if isinstance(s, dict)]
    return valid_sources


def _extract_emby_mediainfo(
    item: dict[str, Any],
    *,
    target_path: str = "",
    expected_media_source_id: str = "",
    media_sources_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """从 Emby 条目提取干净且可被 library_health._parse_mediainfo_file 原生解析的 mediainfo 字典。"""
    ms0, multi = select_emby_source(
        item, target_path, media_sources_override, expected_media_source_id=expected_media_source_id,
    )
    if ms0 is None:
        return None
    # 条目级字段通常属于默认版本，不能混入其他版本的音轨、时长或封装。
    fallback = {} if multi else item
    raw_streams = ms0.get("MediaStreams")
    if not isinstance(raw_streams, list) or not raw_streams:
        fallback_streams = fallback.get("MediaStreams")
        raw_streams = fallback_streams if isinstance(fallback_streams, list) else []
    streams = [s for s in raw_streams if isinstance(s, dict)]

    duration_s: float | None = None
    ticks = _try_float_pos(ms0.get("RunTimeTicks") or fallback.get("RunTimeTicks"))
    if ticks is not None:
        duration_s = round(ticks / 10_000_000.0, 3)

    bit_rate = _try_float_pos(ms0.get("Bitrate"))
    size_bytes = _try_int_pos(ms0.get("Size"))
    if bit_rate is None and size_bytes is not None and duration_s is not None and duration_s > 0:
        bit_rate = round((size_bytes * 8.0) / duration_s, 1)

    width: int | None = None
    height: int | None = None
    video_streams: list[dict[str, Any]] = []
    audio_streams: list[dict[str, Any]] = []
    subtitle_streams: list[dict[str, Any]] = []
    sanitized_streams: list[dict[str, Any]] = []

    for s in streams:
        st_type = text(s.get("Type"))
        low_type = st_type.lower()
        clean_s: dict[str, Any] = {"Type": st_type}
        for k in ("Codec", "Language", "DisplayTitle", "Title", "IsExternal", "IsDefault", "Index", "Channels", "BitRate"):
            if s.get(k) is not None:
                clean_s[k] = s.get(k)
        if low_type == "video":
            w = _try_int_pos(s.get("Width"))
            h = _try_int_pos(s.get("Height"))
            if w is not None:
                clean_s["Width"] = w
                if width is None:
                    width = w
            if h is not None:
                clean_s["Height"] = h
                if height is None:
                    height = h
            if bit_rate is None:
                v_br = _try_float_pos(s.get("BitRate"))
                if v_br is not None:
                    bit_rate = v_br
            video_streams.append(
                {
                    "codec": text(s.get("Codec")) or None,
                    "width": w,
                    "height": h,
                    "bit_rate": _try_float_pos(s.get("BitRate")),
                }
            )
        elif low_type == "audio":
            audio_streams.append(
                {
                    "codec": text(s.get("Codec")) or None,
                    "language": text(s.get("Language")) or None,
                    "channels": _try_int_pos(s.get("Channels")),
                    "display_title": text(s.get("DisplayTitle")) or None,
                }
            )
        elif low_type == "subtitle":
            subtitle_streams.append(
                {
                    "codec": text(s.get("Codec")) or None,
                    "language": text(s.get("Language")) or None,
                    "display_title": text(s.get("DisplayTitle") or s.get("Title")) or None,
                    "is_external": bool(s.get("IsExternal")),
                }
            )
        sanitized_streams.append(clean_s)

    # 必须至少存在有效码率、时长、视频分辨率或媒体流，才算 Emby 已真实探测（拒绝写入空壳假 mediainfo）
    has_real_probe = bool(
        (bit_rate is not None and bit_rate > 0)
        or (width is not None and height is not None)
        or (duration_s is not None and duration_s > 0)
        or sanitized_streams
    )
    if not has_real_probe:
        return None

    sanitized_ms: dict[str, Any] = {
        "Container": text(ms0.get("Container") or fallback.get("Container")) or None,
        "Size": size_bytes,
        "Bitrate": int(round(bit_rate)) if bit_rate is not None else None,
        "RunTimeTicks": int(round(duration_s * 10_000_000.0)) if duration_s is not None else None,
        "MediaStreams": sanitized_streams,
    }
    return {
        "source": "emby_sync",
        "item_id": text(item.get("Id")) or None,
        "media_source_id": text(ms0.get("Id") or expected_media_source_id or item.get("MediaSourceId")) or None,
        "bit_rate": int(round(bit_rate)) if bit_rate is not None else None,
        "duration": duration_s,
        "width": width,
        "height": height,
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "MediaSources": [sanitized_ms],
    }


def _inspect_existing_sidecar(
    sidecar_path: Path,
    *,
    strm_root_resolved: Path | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """D-52: 复用 library_health._parse_mediainfo_file 同口径检查现有侧车是否具备有效 bit_rate（先防软链与越界）。"""
    if sidecar_path.is_symlink() or not sidecar_path.exists():
        return None, False
    if strm_root_resolved is not None:
        try:
            if not is_path_within(sidecar_path.resolve(), strm_root_resolved):
                return None, False
        except OSError as exc:
            logger.debug("inspect existing mediainfo resolve failed path=%s err=%s", sidecar_path, exc)
            return None, False
    try:
        raw = json.loads(sidecar_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception as exc:
        logger.debug("inspect existing mediainfo json failed path=%s err=%s", sidecar_path, exc)
        return None, False
    existing_dict = raw if isinstance(raw, dict) else None
    from app.services.library_health import parse_mediainfo_file

    parsed = parse_mediainfo_file(sidecar_path)
    has_bitrate = bool(parsed and (parsed.get("bit_rate") or 0) > 0)
    return existing_dict, has_bitrate


def _identity_conflict(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> bool:
    # 已知身份不能被空值覆盖，也不能把另一条目的轨道、尺寸和码率拼接起来。
    if not existing:
        return False
    return any(
        text(existing.get(key)) and text(existing[key]) != text(incoming.get(key))
        for key in ("item_id", "media_source_id")
    )


def _merge_mediainfo_fields(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """D-52: 对已存在但字段缺失的侧车按字段补全，保留原有自定义字段不粗暴覆盖。"""
    if not isinstance(existing, dict):
        filled = [k for k in ("bit_rate", "duration", "width", "height", "video_streams", "audio_streams", "subtitle_streams", "MediaSources") if incoming.get(k)]
        return dict(incoming), filled

    if _identity_conflict(existing, incoming):
        return dict(existing), []
    merged = dict(existing)
    filled: list[str] = []

    for num_key in ("bit_rate", "duration", "width", "height"):
        cur_val = _try_float_pos(merged.get(num_key))
        new_val = _try_float_pos(incoming.get(num_key))
        if cur_val is None and new_val is not None:
            merged[num_key] = incoming[num_key]
            filled.append(num_key)

    for list_key in ("video_streams", "audio_streams", "subtitle_streams"):
        cur_list = merged.get(list_key)
        new_list = incoming.get(list_key)
        if (not isinstance(cur_list, list) or not cur_list) and isinstance(new_list, list) and new_list:
            merged[list_key] = new_list
            filled.append(list_key)

    cur_ms = merged.get("MediaSources")
    new_ms = incoming.get("MediaSources")
    if isinstance(new_ms, list) and new_ms:
        cur_ms0 = cur_ms[0] if (isinstance(cur_ms, list) and cur_ms and isinstance(cur_ms[0], dict)) else None
        cur_ms_br = _try_float_pos((cur_ms0 or {}).get("Bitrate"))
        new_ms_br = _try_float_pos((new_ms[0] or {}).get("Bitrate")) if isinstance(new_ms[0], dict) else None
        if cur_ms0 is None or (cur_ms_br is None and new_ms_br is not None):
            merged["MediaSources"] = new_ms
            filled.append("MediaSources")

    if filled:
        merged["source"] = existing.get("source") or incoming.get("source") or "emby_sync"
        if incoming.get("target_name"):
            merged["target_name"] = incoming["target_name"]
        if incoming.get("item_id"):
            merged["item_id"] = incoming["item_id"]
        if incoming.get("media_source_id"):
            merged["media_source_id"] = incoming["media_source_id"]
        if incoming.get("synced_at"):
            merged["synced_at"] = incoming["synced_at"]
    return merged, filled


def _atomic_write_json(target_path: Path, payload: dict[str, Any], *, strm_root_resolved: Path) -> None:
    if len(target_path.name.encode("utf-8")) > _NAME_MAX_BYTES:
        raise ValueError(f"侧车文件名超过 {_NAME_MAX_BYTES} 字节上限：{target_path.name[:80]}")
    resolved_target = target_path.resolve()
    if not resolved_target.is_relative_to(strm_root_resolved):
        raise ValueError(f"目标路径越界：{target_path}")
    ensure_world_readable_dir(target_path.parent, stop_at=strm_root_resolved)
    tmp_path = target_path.with_name(f".strmtmp.{secrets.token_hex(6)}")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp_path), flags, 0o644)
    try:
        ensure_world_readable_file(fd)
        fp = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with fp as fh:
            fh.write(data)
        control = _sync_control.get()
        (control.replace if control else os.replace)(tmp_path, target_path)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError as close_exc:
                logger.debug("_atomic_write_json close raw fd failed: %s", close_exc)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.debug("_atomic_write_json cleanup tmp failed: %s", unlink_exc)
        raise


def _write_sidecar(path: Path, payload: dict[str, Any], root: Path, report: dict[str, Any]) -> bool:
    try:
        _atomic_write_json(path, payload, strm_root_resolved=root)
        return True
    except Exception as exc:
        # 操作系统异常文本可能带有路径、文件名或凭据。只返回稳定的文件标记和错误分类。
        sample = {"file_id": _strm_rel_hash(str(path))[:12], "error": type(exc).__name__, "errno": getattr(exc, "errno", None)}
        report["write_failed"] = report.get("write_failed", 0) + 1
        samples = report.setdefault("write_failed_samples", [])
        if len(samples) < 10:
            samples.append(sample)
            logger.warning("MediaInfo 侧车写入失败：%s", sample)
        return False


def _summarize_writes(reports: list[dict[str, Any]], written: int) -> tuple[bool, dict[str, Any]]:
    stats = read_summary(reports)
    stats["ambiguous_skipped"] = sum(r.get("ambiguous_skipped", 0) for r in reports)
    stats["write_failed"] = sum(r.get("write_failed", 0) for r in reports)
    stats["write_failed_samples"] = [s for r in reports for s in r.get("write_failed_samples", [])][:10]
    ok = any(r["ok"] for r in reports)
    if stats["write_failed"]:
        stats["partial"] = True
        ok = ok and written > 0
    return ok, stats


def _parse_target_extra_config(target: Any) -> dict[str, Any]:
    raw = getattr(target, "extra_config_json", None)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError) as exc:
        logger.debug("mediainfo_sync parse target extra_config_json skipped: %s", exc)
        return {}


def _sync_single_matched_item(
    tgt: dict[str, Any],
    item: dict[str, Any],
    rel: str,
    *,
    strm_root: Path,
    strm_root_resolved: Path,
    url: str,
    token: str,
    timeout: int,
    overwrite: bool,
    probe_missing: bool,
    dry_run: bool,
    probe_budget: int,
    skip_sleep: bool,
    synced_at: str,
    force_backoff_reset: bool,
    backoff_map: dict[str, dict[str, Any]],
    now_ts: float,
    admin_uid: str | None,
    admin_uid_loaded: bool,
    t_entry: dict[str, Any],
    unprobed_rels: list[str],
    planned_samples: list[dict[str, Any]],
    counters: dict[str, int],
) -> tuple[str | None, bool, bool]:
    """处理单个已匹配的 Emby 条目：检查侧车、按需低频探测、合并或落盘。返回 (admin_uid, admin_uid_loaded, backoff_dirty)。"""
    backoff_dirty = False
    strm_file = strm_root / rel
    if not strm_file.resolve().is_relative_to(strm_root_resolved) or strm_file.is_symlink() or not strm_file.is_file():
        return admin_uid, admin_uid_loaded, False
    sidecar_path = _mediainfo_sidecar_path(strm_file)
    if sidecar_path.is_symlink():
        return admin_uid, admin_uid_loaded, False
    sidecar_exists = sidecar_path.exists()
    existing_dict: dict[str, Any] | None = None
    existing_has_bitrate = False
    if sidecar_exists:
        existing_dict, existing_has_bitrate = _inspect_existing_sidecar(
            sidecar_path,
            strm_root_resolved=strm_root_resolved,
        )
        if not overwrite and existing_dict:
            source, _ = select_emby_source(item, text(item.get("Path")))
            identity = {"item_id": item.get("Id"), "media_source_id": (source or {}).get("Id") or item.get("MediaSourceId")}
            if _identity_conflict(existing_dict, identity):
                t_entry["ambiguous_skipped"] += 1
                return admin_uid, admin_uid_loaded, False
        if not overwrite and existing_has_bitrate:
            counters["skipped_existing"] += 1
            return admin_uid, admin_uid_loaded, False
        if not existing_has_bitrate:
            counters["incomplete_existing"] += 1

    path = text(item.get("Path"))
    mi = _extract_emby_mediainfo(item, target_path=path)
    needs_probe = mi is None or not (_try_float_pos(mi.get("bit_rate")) or 0)
    if needs_probe and probe_missing and not dry_run and counters["probed_count"] < probe_budget:
        mtime_ns = _get_strm_mtime_ns(strm_file)
        backed_off, bo_dirty = _is_entry_backed_off(
            backoff_map,
            rel,
            mtime_ns,
            now_ts=now_ts,
            force=force_backoff_reset,
        )
        if bo_dirty:
            backoff_dirty = True
        if backed_off:
            counters["skipped_backoff"] += 1
            return admin_uid, admin_uid_loaded, backoff_dirty
        item_id = text(item.get("Id"))
        if item_id:
            if not admin_uid_loaded:
                admin_uid_loaded = True
                try:
                    admin_uid = _emby_pick_admin_user_id(url, token, timeout)
                except Exception as exc:
                    logger.warning("获取媒体库用户列表失败 target=%s err=%s", tgt["name"], mask_secrets(str(exc)))
                    admin_uid = None
            if admin_uid:
                if counters["probed_count"] > 0 and not skip_sleep:
                    control = _sync_control.get()
                    (control.wait if control else time.sleep)(_PROBE_INTERVAL_SECONDS)
                counters["probed_count"] += 1
                probe_ok = False
                try:
                    probed_sources = _emby_probe_item_media_sources(url, token, admin_uid, item_id, timeout)
                    if select_emby_source(item, path, probed_sources)[0] is None:
                        t_entry["ambiguous_skipped"] += 1
                        return admin_uid, admin_uid_loaded, backoff_dirty
                    probed_mi = _extract_emby_mediainfo(item, target_path=path, media_sources_override=probed_sources)
                    if probed_mi is not None and (mi is None or _try_float_pos(probed_mi.get("bit_rate"))):
                        mi = probed_mi
                        counters["probed_success"] += 1
                        probe_ok = True
                except Exception as exc:
                    logger.debug("emby playbackinfo probe failed item=%s err=%s", item_id, mask_secrets(str(exc)))
                if _record_probe_backoff_outcome(backoff_map, rel, mtime_ns, success=probe_ok, now_ts=now_ts):
                    backoff_dirty = True

    if mi is None:
        t_entry["unprobed"] += 1
        unprobed_rels.append(rel)
        return admin_uid, admin_uid_loaded, backoff_dirty

    mi["target_name"] = tgt["name"]
    mi["item_id"] = text(item.get("Id")) or None
    mi["synced_at"] = synced_at

    if sidecar_exists and not overwrite:
        if _identity_conflict(existing_dict, mi):
            t_entry["ambiguous_skipped"] += 1
            return admin_uid, admin_uid_loaded, backoff_dirty
        final_payload, filled_fields = _merge_mediainfo_fields(existing_dict, mi)
        if not filled_fields:
            t_entry["unprobed"] += 1
            unprobed_rels.append(rel)
            return admin_uid, admin_uid_loaded, backoff_dirty
        action_kind = "merge"
    elif sidecar_exists and overwrite:
        final_payload = mi
        filled_fields = ["overwrite"]
        action_kind = "overwrite"
    else:
        final_payload = mi
        filled_fields = [k for k in ("bit_rate", "duration", "width", "height") if mi.get(k)]
        action_kind = "create"

    if dry_run:
        if action_kind == "create":
            counters["would_create"] += 1
        elif action_kind == "merge":
            counters["would_merge"] += 1
        else:
            counters["would_overwrite"] += 1
        if len(planned_samples) < 15:
            planned_samples.append(
                {
                    "path": rel,
                    "action": action_kind,
                    "filled_fields": filled_fields,
                    "has_emby_bitrate": bool(_try_float_pos(mi.get("bit_rate"))),
                }
            )
        return admin_uid, admin_uid_loaded, backoff_dirty

    if _write_sidecar(sidecar_path, final_payload, strm_root_resolved, t_entry):
        counters["written"] += 1
        if action_kind == "merge":
            counters["merged_count"] += 1
        elif action_kind == "create":
            counters["created"] += 1
        t_entry["written"] += 1
    return admin_uid, admin_uid_loaded, backoff_dirty


def _sync_target_items(
    tgt: dict[str, Any],
    *,
    strm_root: Path,
    strm_root_resolved: Path,
    local_set: set[str],
    strict_index: dict[str, Any] | None = None,
    local_scopes: dict[str, Path] | None = None,
    overwrite: bool,
    probe_missing: bool,
    dry_run: bool,
    timeout: int,
    probe_budget: int,
    skip_sleep: bool,
    synced_at: str,
    force_backoff_reset: bool,
    backoff_map: dict[str, dict[str, Any]],
    now_ts: float,
    handled_rels: set[str],
    unprobed_rels: list[str],
    planned_samples: list[dict[str, Any]],
    counters: dict[str, int],
) -> tuple[dict[str, Any], bool]:
    t_entry: dict[str, Any] = {
        "target_id": tgt["id"],
        "unmatched": 0,
        "kind": tgt["kind"],
        "name": tgt["name"],
        "ok": True,
        "matched": 0,
        "written": 0,
        "unprobed": 0,
        "message": "",
    }
    backoff_dirty = False
    url = tgt["url"]
    control = _sync_control.get()
    if control:
        control.check()
        control.emby_start(len(local_set))
    token = tgt["token"]
    if not url or not token:
        t_entry.update({"ok": False, "message": "缺少媒体库地址或 API Token"})
        return t_entry, False

    admin_uid: str | None = None
    admin_uid_loaded = False
    try:
        validate_outbound_url(url)
        libs = _emby_or_jellyfin_libraries(url, token, timeout)
    except Exception as exc:
        t_entry.update({"ok": False, "message": f"连接媒体库失败：{mask_secrets(str(exc))[:140]}"})
        return t_entry, False

    if not libs:
        admin_uid_loaded = True
        try:
            admin_uid = _emby_pick_admin_user_id(url, token, timeout)
        except Exception as exc:
            t_entry.update({"ok": False, "message": f"获取媒体库用户失败：{mask_secrets(str(exc))[:140]}"})
            return t_entry, False
        if not admin_uid:
            t_entry.update({"ok": False, "message": "无法读取媒体库列表且无法获取当前用户 ID"})
            return t_entry, False
        libs = [{"id": "", "name": "default", "locations": []}]

    matches = StrmMatches(
        local_set, strict_index or build_strict_strm_match_index(local_set, is_safe_suffix=_is_safe_full_rel_suffix),
        strm_root_dir=str(strm_root), path_prefix=tgt.get("path_prefix") or "", strm_path_map=tgt.get("strm_path_map"),
    )
    lib_stats = []
    for lib in libs:
        if control:
            control.check()
        locs = [loc.rstrip("/") for loc in (lib.get("locations") or []) if loc]
        try:
            items = _emby_items_with_media_sources(
                url,
                token,
                str(lib.get("id") or "") or None,
                timeout,
                user_id=admin_uid,
                names=matches.names,
            )
        except Exception as exc:
            lib_stats.append(library_result(lib, error=exc))
            continue
        lib_stats.append(library_result(lib, items))
        matches.consume(items, locs)

    t_entry.update(read_summary(lib_stats), libraries=lib_stats)
    if not any(lib["ok"] for lib in lib_stats):
        t_entry.update(ok=False, message=f"全部媒体库读取失败：{lib_stats[0]['message']}")
        return t_entry, False

    for rel, item in matches.results(t_entry):
        if control:
            control.check()
            if rel in control.handled:
                continue
        if rel in handled_rels:
            continue
        handled_rels.add(rel)
        t_entry["matched"] += 1

        admin_uid, admin_uid_loaded, item_bo_dirty = _sync_single_matched_item(
            tgt,
            item,
            rel,
            strm_root=strm_root,
            strm_root_resolved=local_scopes[rel] if local_scopes is not None else strm_root_resolved,
            url=url,
            token=token,
            timeout=timeout,
            overwrite=overwrite,
            probe_missing=probe_missing,
            dry_run=dry_run,
            probe_budget=probe_budget,
            skip_sleep=skip_sleep,
            synced_at=synced_at,
            force_backoff_reset=force_backoff_reset,
            backoff_map=backoff_map,
            now_ts=now_ts,
            admin_uid=admin_uid,
            admin_uid_loaded=admin_uid_loaded,
            t_entry=t_entry,
            unprobed_rels=unprobed_rels,
            planned_samples=planned_samples,
            counters=counters,
        )
        if item_bo_dirty:
            backoff_dirty = True
        if control:
            control.emby_progress(len(handled_rels), counters)

    t_entry["message"] = f"匹配 {t_entry['matched']} 项，写入 {t_entry['written']} 项，媒体库未探测 {t_entry['unprobed']} 项"
    if t_entry["partial"]:
        t_entry["message"] += "，" + incomplete_message(t_entry)
    if t_entry.get("write_failed"):
        t_entry.update(partial=True, ok=t_entry["written"] > 0)
        t_entry["message"] += f"，写入失败 {t_entry['write_failed']} 项"
    return t_entry, backoff_dirty


def _load_sync_targets_snapshot(
    db: Session | None,
    *,
    strm_root_override: str | None,
    root: str,
) -> tuple[Path, LibraryScope, list[dict[str, Any]]]:
    from app.db.session import boost_sqlite_snapshot, session_scope

    @boost_sqlite_snapshot
    def _read(sess: Session) -> tuple[Path, LibraryScope, list[dict[str, Any]]]:
        cfg = load_effective_strm_config(sess, create_if_missing=False)
        s_root = Path(str(strm_root_override or cfg.get("strm_root_dir") or "/strm"))
        target_rows = list(
            sess.execute(
                select(ExternalMediaTarget).where(
                    ExternalMediaTarget.enabled.is_(True),
                    ExternalMediaTarget.kind.in_(("emby", "jellyfin")),
                )
            )
            .scalars()
            .all()
        )
        snap = []
        for t in target_rows:
            extra = _parse_target_extra_config(t)
            snap.append(
                {
                    "id": int(t.id),
                    "kind": str(t.kind or "emby").strip().lower(),
                    "name": text(t.name) or f"{t.kind or 'Emby'}-{t.id}",
                    "url": text(t.url).rstrip("/"),
                    "token": text(t.token),
                    "path_prefix": text(getattr(t, "path_prefix", "")),
                    "strm_path_map": extra.get("strm_path_map"),
                }
            )
        return s_root, LibraryScope(sess, cfg, root), snap

    if db is not None:
        return _read(db)
    with session_scope(auto_commit=False) as sdb:
        return _read(sdb)


def _build_sync_summary_message(
    *,
    any_target_ok: bool,
    dry_run: bool,
    target_reports: list[dict[str, Any]],
    counters: dict[str, int],
    unprobed_rels: list[str],
    unmatched_strm: int | None,
    rescanned: bool,
) -> str:
    if not any_target_ok:
        first_err = next((str(t.get("message") or "") for t in target_reports if not t.get("ok")), "无法连接媒体库")
        return f"同步 MediaInfo 失败：{first_err}"
    parts_msg: list[str] = []
    if dry_run:
        parts_msg.append(f"预计新建 {counters['would_create']} 项")
        if counters["would_merge"]:
            parts_msg.append(f"字段补全 {counters['would_merge']} 项")
        if counters["would_overwrite"]:
            parts_msg.append(f"覆盖 {counters['would_overwrite']} 项")
        if counters["skipped_existing"]:
            parts_msg.append(f"完整跳过 {counters['skipped_existing']} 项")
        if counters["incomplete_existing"]:
            parts_msg.append(f"发现不完整侧车 {counters['incomplete_existing']} 项")
        if unprobed_rels:
            parts_msg.append(f"Emby 仍缺码率/未探测 {len(unprobed_rels)} 项")
        if unmatched_strm:
            parts_msg.append(f"本地未匹配 {unmatched_strm} 项")
        return "MediaInfo 预演（未写入）：" + "，".join(parts_msg)
    if counters["merged_count"]:
        parts_msg.append(f"写入 {counters['written']} 项（新建 {counters['created']} / 字段补全 {counters['merged_count']}）")
    else:
        parts_msg.append(f"新写入 {counters['written']} 项")
    if counters["skipped_existing"]:
        parts_msg.append(f"已有完整跳过 {counters['skipped_existing']} 项")
    if counters["incomplete_existing"] and counters["merged_count"] < counters["incomplete_existing"]:
        parts_msg.append(f"另有 {counters['incomplete_existing'] - counters['merged_count']} 项不完整侧车待 Emby 探测")
    if counters["probed_count"]:
        parts_msg.append(f"低频触发 Emby 探测 {counters['probed_success']}/{counters['probed_count']} 项成功")
    if unprobed_rels:
        parts_msg.append(f"Emby 尚未探测/缺码率 {len(unprobed_rels)} 项")
    if unmatched_strm:
        parts_msg.append(f"本地未匹配 {unmatched_strm} 项")
    if rescanned:
        parts_msg.append("已自动刷新健康报告")
    title = "MediaInfo 部分同步：" if unmatched_strm is None else "MediaInfo 同步完成："
    return title + "，".join(parts_msg)


def _post_sync_rescan_and_oplog(
    db: Session | None,
    *,
    root: str,
    strm_root_override: str | None,
    trigger: str,
    rescan_health: bool,
    dry_run: bool,
    any_target_ok: bool,
    local_set: set[str],
    handled_rels: set[str],
    unprobed_rels: list[str],
    unmatched_strm: int | None,
    counters: dict[str, int],
    target_reports: list[dict[str, Any]],
    stats: dict[str, Any],
    t0: float,
) -> tuple[bool, str]:
    import gc
    from app.db.session import release_db_and_python_memory, session_scope

    written = counters["written"]
    rescanned = False
    if control := _sync_control.get():
        control.check()
    if rescan_health and written > 0 and not dry_run:
        try:
            from app.services import library_health as health_service

            def _do_rescan(wdb: Session) -> None:
                report = health_service.scan_library_health(
                    wdb,
                    root=root,
                    strm_root_override=strm_root_override,
                )
                rc = report.get("counts") or {}
                sev_tot = int(report.get("severe_total") or 0)
                info_tot = int(report.get("info_total") or 0)
                rescan_summary = (
                    f"库健康扫描完成（补齐 MediaInfo 后自动刷新，视频 {report.get('total_videos', 0)} / 作品 {report.get('total_works', 0)}）："
                    f"需处理 {sev_tot} 项 / 仅提示 {info_tot} 项；"
                    f"重复 {rc.get('duplicate', 0)}、低码率 {rc.get('low_bitrate', 0)}、"
                    f"质量未知 {rc.get('quality_unknown', 0)}、"
                    f"无字幕 {rc.get('no_subtitle', 0)}、字幕未知 {rc.get('unknown_subtitle', 0)}、"
                    f"无封面 {rc.get('no_poster', 0)}、命名不规范 {rc.get('bad_naming', 0)}"
                )
                operation_logs.write_operation_log(
                    wdb,
                    module="library_health",
                    action="manual",
                    status="success",
                    trigger=trigger,
                    target_type="library_health",
                    target_id="mediainfo-rescan",
                    target_name=f"媒体库健康扫描（{report.get('root') or root}）",
                    summary=rescan_summary,
                    detail=report,
                    duration_ms=int(report.get("duration_ms") or 0),
                )

            if db is not None:
                with db.begin_nested():
                    _do_rescan(db)
            else:
                with session_scope() as wdb:
                    _do_rescan(wdb)
            rescanned = True
        except Exception as exc:
            logger.warning("补齐 mediainfo 后自动重扫媒体库健康失败: %s", exc)

    msg = _build_sync_summary_message(
        any_target_ok=any_target_ok,
        dry_run=dry_run,
        target_reports=target_reports,
        counters=counters,
        unprobed_rels=unprobed_rels,
        unmatched_strm=unmatched_strm,
        rescanned=rescanned,
    )
    if stats["write_failed"]:
        title = "MediaInfo 部分写入失败" if written else "MediaInfo 写入失败"
        msg = f"{title}，已写入 {written} 项，写入失败 {stats['write_failed']} 项，请检查目录权限和剩余空间"
    if (stats["failed_libraries"] or stats["truncated"]) and (any_target_ok or stats["write_failed"]):
        msg += f"。{incomplete_message(stats)}，未判断未匹配总数"
    if stats["ambiguous_skipped"]:
        msg += f"。跳过 {stats['ambiguous_skipped']} 个无法确认对应文件的条目"
    duration_ms = int((time.monotonic() - t0) * 1000)
    if not dry_run:
        try:
            def _write_sync_oplog(wdb: Session) -> None:
                operation_logs.write_operation_log(
                    wdb,
                    module="strm_scrape",
                    action="sync_mediainfo",
                    status="partial" if any_target_ok and stats["partial"] else ("success" if any_target_ok else "failed"),
                    trigger=trigger,
                    target_type="library_health",
                    target_id=str(root),
                    target_name=f"MediaInfo 同步 ({root})",
                    summary=msg,
                    detail={
                        "root": root,
                        **stats,
                        "total_strm": len(local_set),
                        "matched_emby": len(handled_rels),
                        "written": written,
                        "created": counters["created"],
                        "merged": counters["merged_count"],
                        "skipped_existing": counters["skipped_existing"],
                        "incomplete_existing": counters["incomplete_existing"],
                        "unprobed_in_emby": len(unprobed_rels),
                        "probed_count": counters["probed_count"],
                        "probed_success": counters["probed_success"],
                        "unmatched_strm": unmatched_strm,
                        "rescanned": rescanned,
                    },
                    duration_ms=duration_ms,
                )

            if db is not None:
                with db.begin_nested():
                    _write_sync_oplog(db)
            else:
                with session_scope() as wdb:
                    _write_sync_oplog(wdb)
        except Exception as exc:
            logger.debug("sync_mediainfo_from_emby write op_log failed: %s", exc)
    cleanup = gc.collect if db is not None else release_db_and_python_memory
    cleanup()
    return rescanned, msg


def _empty_sync_result(
    *,
    ok: bool,
    dry_run: bool,
    strm_root: Path,
    root: str,
    total_strm: int,
    unmatched_strm: int | None,
    message: str,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "root": root,
        "ambiguous_skipped": 0,
        "write_failed": 0,
        "write_failed_samples": [],
        **read_summary([]),
        "dry_run": bool(dry_run),
        "strm_root": str(strm_root),
        "total_strm": total_strm,
        "matched_emby": 0,
        "written": 0,
        "created": 0,
        "merged": 0,
        "skipped_existing": 0,
        "incomplete_existing": 0,
        "would_create": 0,
        "would_merge": 0,
        "would_overwrite": 0,
        "unprobed_in_emby": 0,
        "probed_count": 0,
        "probed_success": 0,
        "unmatched_strm": unmatched_strm,
        "rescanned": False,
        "targets": [],
        "unprobed_samples": [],
        "planned_samples": [],
        "message": message,
    }


def sync_mediainfo_from_emby(
    db: Session | None = None,
    *,
    root: str = "/",
    overwrite: bool = False,
    probe_missing: bool = False,
    max_probe: int = 15,
    rescan_health: bool = True,
    dry_run: bool = False,
    timeout: int = 15,
    trigger: str = "manual",
    strm_root_override: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """从已启用的 Emby / Jellyfin 媒体库同步 MediaInfo 侧车文件（*-mediainfo.json），并可选立即刷新库健康报告。"""
    t0 = time.monotonic()
    root = normalize_library_root(root)
    strm_root, scope, targets_snap = _load_sync_targets_snapshot(db, root=root, strm_root_override=strm_root_override)
    try:
        scopes = {sub: local_scope_path(strm_root, sub) for sub in scope.local_roots(strm_root)}
        strm_root_resolved = scopes[root]
        all_local_rels = local_strm_paths(strm_root)
    except (OSError, ValueError) as exc:
        logger.warning("无法建立本地 STRM 索引：%s", mask_secrets(str(exc)))
        return _empty_sync_result(
            ok=False, dry_run=dry_run, strm_root=strm_root, root=root, total_strm=0, unmatched_strm=None,
            message="无法核对本地媒体库目录，请检查目录位置和读取权限",
        )
    # 全库索引仅用于消歧。每个允许写入的文件还要通过所属子树的实际路径校验。
    local_scopes = None
    local_set = all_local_rels
    if root != "/":
        local_scopes = {}
        for rel in all_local_rels:
            sub = root if rel.startswith(root[1:] + "/") else f"/{rel.partition('/')[0]}{root}"
            if sub in scopes and rel.startswith(sub[1:] + "/"):
                local_scopes[rel] = scopes[sub]
        local_set = set(local_scopes)
    strict_idx = build_strict_strm_match_index(all_local_rels, allowed=local_set, is_safe_suffix=_is_safe_full_rel_suffix)

    if not targets_snap:
        return _empty_sync_result(
            ok=False,
            dry_run=dry_run,
            strm_root=strm_root,
            root=root,
            total_strm=len(local_set),
            unmatched_strm=len(local_set),
            message="未找到启用中的 Emby/Jellyfin 媒体库目标，请先在「媒体库目标」中配置并启用后再试",
        )

    if not local_set:
        return _empty_sync_result(
            ok=True,
            dry_run=dry_run,
            strm_root=strm_root,
            root=root,
            total_strm=0,
            unmatched_strm=0,
            message=f"所选目录（{root}）暂无 .strm 文件",
        )

    probe_budget = max(1, min(int(max_probe or 15), 30)) if (probe_missing and not dry_run) else 0
    counters: dict[str, int] = {
        "probed_count": 0,
        "probed_success": 0,
        "written": 0,
        "created": 0,
        "merged_count": 0,
        "skipped_existing": 0,
        "incomplete_existing": 0,
        "would_create": 0,
        "would_merge": 0,
        "would_overwrite": 0,
        "skipped_backoff": 0,
    }
    planned_samples: list[dict[str, Any]] = []
    unprobed_rels: list[str] = []
    handled_rels: set[str] = set()
    target_reports: list[dict[str, Any]] = []
    synced_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    skip_sleep = os.getenv("XXM_TESTING") == "1"
    force_backoff_reset = bool(force or overwrite) or str(trigger or "").strip().lower() in ("manual", "manual_rescan")
    backoff_map = _load_fail_backoff_map()
    backoff_dirty = False
    now_ts = time.time()

    for tgt in targets_snap:
        t_entry, t_bo_dirty = _sync_target_items(
            tgt,
            strm_root=strm_root,
            strm_root_resolved=strm_root_resolved,
            local_set=local_set,
            strict_index=strict_idx,
            local_scopes=local_scopes,
            overwrite=overwrite,
            probe_missing=probe_missing,
            dry_run=dry_run,
            timeout=timeout,
            probe_budget=probe_budget,
            skip_sleep=skip_sleep,
            synced_at=synced_at,
            force_backoff_reset=force_backoff_reset,
            backoff_map=backoff_map,
            now_ts=now_ts,
            handled_rels=handled_rels,
            unprobed_rels=unprobed_rels,
            planned_samples=planned_samples,
            counters=counters,
        )
        if t_bo_dirty:
            backoff_dirty = True
        target_reports.append(t_entry)

    if backoff_dirty:
        try:
            _save_fail_backoff_map(backoff_map)
        except Exception as bo_exc:
            logger.debug("save mediainfo_fail_backoff.json skipped: %s", bo_exc)

    written = counters["written"]
    created = counters["created"]
    merged_count = counters["merged_count"]
    skipped_existing = counters["skipped_existing"]
    incomplete_existing = counters["incomplete_existing"]
    would_create = counters["would_create"]
    would_merge = counters["would_merge"]
    would_overwrite = counters["would_overwrite"]
    probed_count = counters["probed_count"]
    probed_success = counters["probed_success"]

    any_target_ok, stats = _summarize_writes(target_reports, written)
    read_incomplete = stats["failed_libraries"] or stats["truncated"]
    unmatched_strm = None if read_incomplete else max(0, len(local_set) - len(handled_rels))
    rescanned, msg = _post_sync_rescan_and_oplog(
        db,
        root=root,
        strm_root_override=strm_root_override,
        trigger=trigger,
        rescan_health=rescan_health,
        dry_run=dry_run,
        any_target_ok=any_target_ok,
        local_set=local_set,
        handled_rels=handled_rels,
        unprobed_rels=unprobed_rels,
        unmatched_strm=unmatched_strm,
        counters=counters,
        target_reports=target_reports,
        stats=stats,
        t0=t0,
    )

    return {
        "ok": any_target_ok,
        "root": root,
        **stats,
        "dry_run": bool(dry_run),
        "strm_root": str(strm_root),
        "total_strm": len(local_set),
        "matched_emby": len(handled_rels),
        "written": written,
        "created": created,
        "merged": merged_count,
        "skipped_existing": skipped_existing,
        "incomplete_existing": incomplete_existing,
        "would_create": would_create,
        "would_merge": would_merge,
        "would_overwrite": would_overwrite,
        "unprobed_in_emby": len(unprobed_rels),
        "probed_count": probed_count,
        "probed_success": probed_success,
        "unmatched_strm": unmatched_strm,
        "rescanned": rescanned,
        "targets": target_reports,
        "unprobed_samples": unprobed_rels[:10],
        "planned_samples": planned_samples,
        "message": msg,
    }


def _emby_or_jellyfin_libraries(url: str, token: str, timeout: int) -> list[dict[str, Any]]:
    resp = _emby_or_jellyfin_request(
        "GET",
        url,
        "/Library/VirtualFolders",
        token=token,
        timeout=(min(8, timeout), timeout),
    )
    status_code = int(getattr(resp, "status_code", 200) or 200)
    if status_code in (401, 403):
        # A-M2: 非管理员 Token 调 VirtualFolders 遇 401/403 降级返回 []，不中止整个目标
        logger.debug("emby/jellyfin VirtualFolders HTTP %s, degrading locs=[]", status_code)
        return []
    resp.raise_for_status()
    raw = resp.json()
    rows = raw if isinstance(raw, list) else (raw.get("Items") if isinstance(raw, dict) else [])
    libs: list[dict[str, Any]] = []
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        lid = text(item.get("ItemId") or item.get("Id"))
        if not lid:
            continue
        libs.append(
            {
                "id": lid,
                "name": text(item.get("Name")),
                "locations": [text(p) for p in (item.get("Locations") or []) if text(p)],
            }
        )
    return libs


def _detect_strm_drive_key(strm_file: Path) -> str:
    """读取本地 .strm 首行识别网盘类型（用于 115 >=3s / 其他 >=2s 节奏分档）。"""
    try:
        if not strm_file.exists() or not strm_file.is_file():
            return ""
        raw = strm_file.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        first = raw[0].strip() if raw else ""
        if not first:
            return ""
        low = first.lower()
        for prefix in ("/dl2/", "/dl/"):
            idx = low.find(prefix)
            if idx >= 0:
                rest = low[idx + len(prefix) :]
                drive = rest.split("/", 1)[0].strip()
                if drive:
                    return drive
    except OSError as exc:
        logger.debug("preprobe detect strm drive skipped path=%s err=%s", strm_file, exc)
    return ""


def _collect_changed_strm_rels(
    strm_root: Path,
    *,
    changed_strm_paths: Sequence[str] | None,
    changed_dirs: Sequence[str] | None,
    hard_cap: int,
) -> list[str]:
    """收集本次变更的相对 .strm 路径，严格限于变更文件或变更父目录（绝不扫描全库）。"""
    out: list[str] = []
    seen: set[str] = set()
    root_resolved = strm_root.resolve()
    scan_limit = max(1, int(hard_cap)) + 1

    if changed_strm_paths:
        for raw in changed_strm_paths:
            rel = str(raw or "").strip().replace("\\", "/").lstrip("/")
            if not rel or not rel.lower().endswith(".strm"):
                continue
            cand = strm_root / rel
            try:
                cand_resolved = cand.resolve()
                if not cand_resolved.is_relative_to(root_resolved):
                    continue
                norm_rel = cand_resolved.relative_to(root_resolved).as_posix()
            except (OSError, ValueError) as exc:
                logger.debug("preprobe skip invalid strm rel=%s err=%s", rel, exc)
                continue
            if norm_rel in seen:
                continue
            seen.add(norm_rel)
            out.append(norm_rel)
            if len(out) >= scan_limit:
                return out
        return out

    if not changed_dirs or not strm_root.exists():
        return out

    for raw_dir in changed_dirs:
        rel_dir = str(raw_dir or "").strip().replace("\\", "/").strip("/")
        target_dir = strm_root if (not rel_dir or rel_dir == ".") else (strm_root / rel_dir)
        try:
            resolved_dir = target_dir.resolve()
            if not resolved_dir.is_relative_to(root_resolved) or not resolved_dir.exists() or not resolved_dir.is_dir():
                continue
            for child in sorted(resolved_dir.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_file() or child.suffix.lower() != ".strm":
                    continue
                try:
                    child_resolved = child.resolve()
                    if not child_resolved.is_relative_to(root_resolved):
                        continue
                    rel = child_resolved.relative_to(root_resolved).as_posix()
                except (OSError, ValueError) as child_exc:
                    logger.debug("preprobe skip unsafe strm child=%s err=%s", child, child_exc)
                    continue
                if rel in seen:
                    continue
                seen.add(rel)
                out.append(rel)
                if len(out) >= scan_limit:
                    return out
        except OSError as exc:
            logger.debug("preprobe scan changed_dir=%s skipped: %s", rel_dir, exc)
    return out


def _derive_local_search_terms(changed_rels: list[str], *, max_terms: int = 15) -> list[str]:
    """M-8: 优先按去重后的剧集/影片父目录生成有界局部搜索词，再补充文件 stem，避免多剧批次被单剧集名挤占配额。"""
    dir_terms: list[str] = []
    stem_terms: list[str] = []
    seen_dirs: set[str] = set()
    seen_stems: set[str] = set()

    for rel in changed_rels:
        parts = [p for p in rel.split("/") if p]
        if not parts:
            continue
        if len(parts) >= 2:
            parent = parts[-2]
            show_or_movie_dir = parts[-3] if (_GENERIC_SEASON_DIR_RE.match(parent) and len(parts) >= 3) else parent
            cleaned_dir = show_or_movie_dir.strip()
            if cleaned_dir and not _GENERIC_SEASON_DIR_RE.match(cleaned_dir):
                low_d = cleaned_dir.lower()
                if low_d not in seen_dirs:
                    seen_dirs.add(low_d)
                    dir_terms.append(cleaned_dir)
        stem = Path(parts[-1]).stem.strip()
        if stem:
            low_s = stem.lower()
            if low_s not in seen_stems:
                seen_stems.add(low_s)
                stem_terms.append(stem)

    terms: list[str] = []
    seen_all: set[str] = set()
    for cand in (*dir_terms, *stem_terms):
        low = cand.lower()
        if low in seen_all:
            continue
        seen_all.add(low)
        terms.append(cand)
        if len(terms) >= max_terms:
            break
    return terms


def _is_work_directory(part: str) -> bool:
    name = part.strip(" []._-【】()")
    return bool(name and not _GENERIC_SEASON_DIR_RE.fullmatch(name) and not _QUALITY_DIR_RE.fullmatch(name))


def _is_safe_full_rel_suffix(rel: str) -> bool:
    """季、清晰度、编码等通用目录组合也不能标识作品。"""
    parts = str(rel or "").replace("\\", "/").split("/")
    return any(_is_work_directory(part) for part in parts[:-1])


def _clean_media_search_title(raw_name: str) -> str:
    """剥离目录/文件名中的 (2023) / {tmdb-...} / [...] 等标注，提取净片名供 Emby/Jellyfin SearchTerm 检索。"""
    cleaned = _TITLE_NOISE_TAG_RE.sub(" ", str(raw_name or ""))
    cleaned = re.sub(r"[\s._]+", " ", cleaned).strip(" -_.")
    return cleaned


def _match_emby_path_to_changed_strm_strict(
    emby_path: str,
    locs: list[str],
    rel_set: set[str],
    *,
    strm_root_dir: str = "",
    path_prefix: str = "",
    strm_path_map: Any = None,
    strict_index: dict[str, Any] | None = None,
) -> str | None:
    index = strict_index or build_strict_strm_match_index(rel_set, is_safe_suffix=_is_safe_full_rel_suffix)
    matches = StrmMatches(rel_set, index, strm_root_dir=strm_root_dir, path_prefix=path_prefix, strm_path_map=strm_path_map)
    return matches.resolve(emby_path, locs)[0]


def _derive_phase2_lookup_targets(remaining_rels: list[str]) -> list[tuple[bool, str]]:
    """为阶段 1 未命中的老/原地替换条目提取去重后的 (is_series, clean_title) 检索目标。"""
    targets: list[tuple[bool, str]] = []
    seen: set[tuple[bool, str]] = set()
    for rel in remaining_rels:
        parts = [p for p in str(rel or "").split("/") if p]
        if not parts:
            continue
        stem = Path(parts[-1]).stem
        is_series = bool(_EPISODE_FILE_RE.search(stem) or any(_GENERIC_SEASON_DIR_RE.fullmatch(p) for p in parts[:-1]))
        raw_title = next((p for p in reversed(parts[:-1]) if _is_work_directory(p)), stem)
        clean = _clean_media_search_title(raw_title)
        if not clean:
            continue
        key = (is_series, clean.lower())
        if key in seen:
            continue
        seen.add(key)
        targets.append((is_series, clean))
    return targets


def _find_emby_items_locally(
    url: str,
    token: str,
    *,
    changed_rels: list[str],
    all_local_rels: set[str] | None = None,
    stats: dict[str, Any] | None = None,
    locations: list[str],
    timeout: int,
    max_queries: int = 15,
    user_id: str | None = None,
    strm_root_dir: str = "",
    path_prefix: str = "",
    strm_path_map: Any = None,
    cancel_event: threading.Event | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """B-1 两阶段局部检索 Emby/Jellyfin 条目：
    阶段 1 先查最近入库 100 条（无 SearchTerm，不受剧集名『第 1 集』或年份标注影响）；
    阶段 2 仅对未命中条目剥离年份/标签后按 Movie 或 Series->ParentId(Episode) 回退检索。
    """
    rel_set = set(changed_rels)
    if not rel_set or (cancel_event is not None and cancel_event.is_set()):
        return []
    if all_local_rels is None:
        all_local_rels = local_strm_paths(Path(strm_root_dir or "/strm"))
    strict_idx = build_strict_strm_match_index(all_local_rels, allowed=rel_set, is_safe_suffix=_is_safe_full_rel_suffix)
    matches = StrmMatches(rel_set, strict_idx, strm_root_dir=strm_root_dir, path_prefix=path_prefix, strm_path_map=strm_path_map)
    items_path = f"/Users/{user_id}/Items" if user_id else "/Items"

    # 阶段 1（主路径）：单次 O(1) 最近入库 Top-100 索引查询（不带 SearchTerm）
    resp1 = _emby_or_jellyfin_request(
        "GET",
        url,
        items_path,
        token=token,
        params={
            "Recursive": "true",
            "IncludeItemTypes": _ITEM_TYPES,
            "Fields": "Path,MediaSources,MediaStreams",
            "EnableImages": "false",
            "SortBy": "DateCreated",
            "SortOrder": "Descending",
            "Limit": 100,
        },
        timeout=(min(8, timeout), timeout),
    )
    resp1.raise_for_status()
    raw1 = resp1.json() if resp1.text else {}
    matches.consume(raw1.get("Items") or [] if isinstance(raw1, dict) else [], locations)
    pending = matches.remaining()
    remaining = [r for r in changed_rels if r in pending]
    lookup_targets = _derive_phase2_lookup_targets(remaining)
    queries_used = 0
    query_cap = max(1, int(max_queries or 15))

    for is_series, clean_title in lookup_targets:
        if not matches.remaining() or queries_used >= query_cap:
            break
        if cancel_event is not None and cancel_event.is_set():
            break

        if is_series:
            queries_used += 1
            r_ser = _emby_or_jellyfin_request(
                "GET",
                url,
                items_path,
                token=token,
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Series",
                    "EnableImages": "false",
                    "SearchTerm": clean_title,
                    "Limit": 20,
                },
                timeout=(min(8, timeout), timeout),
            )
            r_ser.raise_for_status()
            raw_ser = r_ser.json() if r_ser.text else {}
            series_rows = raw_ser.get("Items") if isinstance(raw_ser, dict) else []
            for ser in (series_rows or [])[:3]:
                if not matches.remaining() or queries_used >= query_cap:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                if not isinstance(ser, dict):
                    continue
                series_id = text(ser.get("Id"))
                if not series_id:
                    continue
                queries_used += 1
                r_eps = _emby_or_jellyfin_request(
                    "GET",
                    url,
                    items_path,
                    token=token,
                    params={
                        "ParentId": series_id,
                        "Recursive": "true",
                        "IncludeItemTypes": "Episode",
                        "Fields": "Path,MediaSources,MediaStreams",
                        "EnableImages": "false",
                        "Limit": 200,
                    },
                    timeout=(min(8, timeout), timeout),
                )
                r_eps.raise_for_status()
                raw_eps = r_eps.json() if r_eps.text else {}
                matches.consume(raw_eps.get("Items") or [] if isinstance(raw_eps, dict) else [], locations)
        else:
            queries_used += 1
            r_mov = _emby_or_jellyfin_request(
                "GET",
                url,
                items_path,
                token=token,
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie",
                    "Fields": "Path,MediaSources,MediaStreams",
                    "EnableImages": "false",
                    "SortBy": "DateCreated",
                    "SortOrder": "Descending",
                    "SearchTerm": clean_title,
                    "Limit": 30,
                },
                timeout=(min(8, timeout), timeout),
            )
            r_mov.raise_for_status()
            raw_mov = r_mov.json() if r_mov.text else {}
            matches.consume(raw_mov.get("Items") or [] if isinstance(raw_mov, dict) else [], locations)

    return matches.results(stats if stats is not None else {})


def _preprobe_write_sidecar_if_needed(
    tgt: dict[str, Any],
    *,
    strm_file: Path,
    strm_root_resolved: Path,
    item_id: str,
    mi: dict[str, Any],
    synced_at: str,
    totals: dict[str, int],
    t_rep: dict[str, Any],
) -> None:
    sidecar_path = _mediainfo_sidecar_path(strm_file)
    if len(sidecar_path.name.encode("utf-8")) > _NAME_MAX_BYTES:
        logger.debug("preprobe sidecar name exceeds %d bytes, skipped: %s", _NAME_MAX_BYTES, sidecar_path.name[:80])
        return
    if sidecar_path.is_symlink():
        logger.debug("preprobe skip symlink sidecar path=%s", sidecar_path)
        return
    existing_dict: dict[str, Any] | None = None
    existing_complete = False
    strm_newer = False
    if sidecar_path.exists():
        try:
            strm_newer = strm_file.stat().st_mtime > sidecar_path.stat().st_mtime
        except OSError as st_exc:
            logger.debug("preprobe compare mtime skipped path=%s err=%s", sidecar_path, st_exc)
        existing_dict, existing_complete = _inspect_existing_sidecar(
            sidecar_path,
            strm_root_resolved=strm_root_resolved,
        )
    mi["item_id"] = item_id
    if not strm_newer and _identity_conflict(existing_dict, mi):
        t_rep["ambiguous_skipped"] = t_rep.get("ambiguous_skipped", 0) + 1
        return
    if (not existing_complete) or strm_newer:
        mi["target_name"] = tgt["name"]
        mi["synced_at"] = synced_at
        if strm_newer:
            final_payload = mi
            should_write = True
        elif existing_dict is not None:
            final_payload, filled = _merge_mediainfo_fields(existing_dict, mi)
            should_write = bool(filled)
        else:
            final_payload = mi
            should_write = True
        if should_write and _write_sidecar(sidecar_path, final_payload, strm_root_resolved, t_rep):
            totals["sidecars_written"] += 1
            t_rep["sidecars_written"] += 1


def _preprobe_probe_one_item(
    tgt: dict[str, Any],
    *,
    url: str,
    token: str,
    admin_uid: str,
    item: dict[str, Any],
    item_id: str,
    rel: str,
    strm_file: Path,
    mtime_ns: int,
    mi: dict[str, Any] | None,
    timeout: int,
    interval_115: float,
    interval_other: float,
    eff_skip_sleep: bool,
    cancel_event: threading.Event | None,
    backoff_map: dict[str, dict[str, Any]],
    now_ts: float,
    consecutive_net_errors: int,
    totals: dict[str, int],
    t_rep: dict[str, Any],
) -> tuple[dict[str, Any] | None, int, bool, bool, bool, str]:
    """执行单条 PlaybackInfo 预探测与退避记录。返回 (mi, consecutive_net_errors, backoff_dirty, cancelled, should_break_or_continue, aborted_reason)。"""
    backoff_dirty = False
    drive_key = _detect_strm_drive_key(strm_file)
    step_interval = interval_115 if drive_key == "115" else interval_other
    if totals["probed_total"] > 0 and not eff_skip_sleep:
        if cancel_event is not None:
            if cancel_event.wait(step_interval):
                return mi, consecutive_net_errors, False, True, True, ""
        else:
            time.sleep(step_interval)

    totals["probed_total"] += 1
    t_rep["probed"] += 1
    probe_ok = False
    try:
        probed_sources = _emby_probe_item_media_sources(url, token, admin_uid, item_id, timeout)
        consecutive_net_errors = 0
        path = text(item.get("Path"))
        if select_emby_source(item, path, probed_sources)[0] is None:
            t_rep["ambiguous_skipped"] += 1
            return None, consecutive_net_errors, False, False, False, "__continue__"
        probed_mi = _extract_emby_mediainfo(item, target_path=path, media_sources_override=probed_sources)
        if probed_mi is not None and (mi is None or _try_float_pos(probed_mi.get("bit_rate")) is not None):
            mi = probed_mi
            totals["probed_success"] += 1
            t_rep["probed_success"] += 1
            probe_ok = True
    except requests.HTTPError as http_exc:
        resp_obj = getattr(http_exc, "response", None)
        http_status = int(getattr(resp_obj, "status_code", 0) or 0)
        logger.warning("preprobe PlaybackInfo HTTP error target=%s item=%s status=%s err=%s", tgt["name"], item_id, http_status, mask_secrets(str(http_exc))[:140])
        resp_text = str(getattr(resp_obj, "text", "") or "")[:400] if resp_obj is not None else ""
        if is_hard_policy_block_error(http_exc, resp_text):
            t_rep["ok"] = False
            return mi, consecutive_net_errors, False, False, True, "命中账号播放保护策略（如主号仅存片不播放），后台预探测已快速跳过熔断"
        if http_status in (401, 403, 429):
            t_rep["ok"] = False
            return mi, consecutive_net_errors, False, False, True, f"PlaybackInfo 返回 HTTP {http_status}，已熔断中止"
        if _record_probe_backoff_outcome(backoff_map, rel, mtime_ns, success=False, now_ts=now_ts):
            backoff_dirty = True
        consecutive_net_errors += 1
        if consecutive_net_errors >= 2:
            t_rep["ok"] = False
            return mi, consecutive_net_errors, backoff_dirty, False, True, f"PlaybackInfo 连续 {consecutive_net_errors} 次异常，已熔断中止"
        return mi, consecutive_net_errors, backoff_dirty, False, False, "__continue__"
    except Exception as exc:
        if is_hard_policy_block_error(exc):
            t_rep["ok"] = False
            return mi, consecutive_net_errors, False, False, True, "命中账号播放保护策略（如主号仅存片不播放），后台预探测已快速跳过熔断"
        consecutive_net_errors += 1
        logger.warning("preprobe PlaybackInfo failed target=%s item=%s consecutive=%d err=%s", tgt["name"], item_id, consecutive_net_errors, mask_secrets(str(exc))[:140])
        if _record_probe_backoff_outcome(backoff_map, rel, mtime_ns, success=False, now_ts=now_ts):
            backoff_dirty = True
        if consecutive_net_errors >= 2:
            t_rep["ok"] = False
            return mi, consecutive_net_errors, backoff_dirty, False, True, f"PlaybackInfo 连续 {consecutive_net_errors} 次超时/网络异常，已熔断中止"
        return mi, consecutive_net_errors, backoff_dirty, False, False, "__continue__"
    if _record_probe_backoff_outcome(backoff_map, rel, mtime_ns, success=probe_ok, now_ts=now_ts):
        backoff_dirty = True
    return mi, consecutive_net_errors, backoff_dirty, False, False, ""


def _preprobe_single_target(
    tgt: dict[str, Any],
    *,
    batch_rels: list[str],
    all_local_rels: set[str],
    eff_root_str: str,
    strm_root: Path,
    strm_root_resolved: Path,
    timeout: int,
    max_batch: int,
    interval_115: float,
    interval_other: float,
    eff_skip_sleep: bool,
    write_sidecar: bool,
    synced_at: str,
    cancel_event: threading.Event | None,
    force_backoff_reset: bool,
    backoff_map: dict[str, dict[str, Any]],
    now_ts: float,
    totals: dict[str, int],
) -> tuple[dict[str, Any], bool, bool]:
    t_rep: dict[str, Any] = {
        "target_id": tgt["id"],
        "kind": tgt["kind"],
        "name": tgt["name"],
        "ok": True,
        "matched": 0,
        "probed": 0,
        "probed_success": 0,
        "sidecars_written": 0,
        "skipped_backoff": 0,
        "message": "",
    }
    backoff_dirty = False
    cancelled_midway = False
    url = tgt["url"]
    token = tgt["token"]
    if not url or not token:
        t_rep.update({"ok": False, "message": "缺少媒体库地址或 API Token"})
        return t_rep, False, False

    admin_uid: str | None = None
    admin_err: str = ""
    try:
        validate_outbound_url(url)
        libs = _emby_or_jellyfin_libraries(url, token, timeout)
        locs: list[str] = []
        for lib in libs:
            for loc in lib.get("locations") or []:
                cleaned = str(loc or "").rstrip("/")
                if cleaned and cleaned not in locs:
                    locs.append(cleaned)
        try:
            admin_uid = _emby_pick_admin_user_id(url, token, timeout)
        except Exception as uid_exc:
            admin_err = mask_secrets(str(uid_exc))[:140]
            logger.warning("preprobe pick user failed target=%s err=%s", tgt["name"], admin_err)
            admin_uid = None
        matched_items = _find_emby_items_locally(
            url,
            token,
            changed_rels=batch_rels,
            all_local_rels=all_local_rels,
            stats=t_rep,
            locations=locs,
            timeout=timeout,
            max_queries=max_batch,
            user_id=admin_uid,
            strm_root_dir=eff_root_str,
            path_prefix=tgt.get("path_prefix") or "",
            strm_path_map=tgt.get("strm_path_map"),
            cancel_event=cancel_event,
        )
    except Exception as exc:
        t_rep.update({"ok": False, "message": f"局部检索失败：{mask_secrets(str(exc))[:140]}"})
        return t_rep, False, False

    t_rep["matched"] = len(matched_items)
    consecutive_net_errors = 0
    aborted_reason = ""

    for rel, item in matched_items:
        if cancel_event is not None and cancel_event.is_set():
            cancelled_midway = True
            break
        if t_rep["probed"] >= max_batch:
            break
        item_id = text(item.get("Id"))
        if not item_id:
            continue

        path = text(item.get("Path"))
        mi = _extract_emby_mediainfo(item, target_path=path)
        needs_probe = mi is None or not (_try_float_pos(mi.get("bit_rate")) or 0)
        strm_file = strm_root / rel
        mtime_ns = _get_strm_mtime_ns(strm_file)

        if needs_probe:
            backed_off, bo_dirty = _is_entry_backed_off(
                backoff_map,
                rel,
                mtime_ns,
                now_ts=now_ts,
                force=force_backoff_reset,
            )
            if bo_dirty:
                backoff_dirty = True
            if backed_off:
                t_rep["skipped_backoff"] += 1
                totals["skipped_backoff"] += 1
                continue
            if not admin_uid:
                aborted_reason = f"无法获取媒体库用户 ID，中止预探测{('：' + admin_err) if admin_err else ''}"
                t_rep["ok"] = False
                logger.warning("preprobe aborted target=%s reason=%s", tgt["name"], aborted_reason)
                break

            mi, consecutive_net_errors, p_bo_dirty, p_cancelled, p_break, p_abort = _preprobe_probe_one_item(
                tgt,
                url=url,
                token=token,
                admin_uid=admin_uid,
                item=item,
                item_id=item_id,
                rel=rel,
                strm_file=strm_file,
                mtime_ns=mtime_ns,
                mi=mi,
                timeout=timeout,
                interval_115=interval_115,
                interval_other=interval_other,
                eff_skip_sleep=eff_skip_sleep,
                cancel_event=cancel_event,
                backoff_map=backoff_map,
                now_ts=now_ts,
                consecutive_net_errors=consecutive_net_errors,
                totals=totals,
                t_rep=t_rep,
            )
            if p_bo_dirty:
                backoff_dirty = True
            if p_cancelled:
                cancelled_midway = True
                break
            if p_break:
                aborted_reason = p_abort
                break
            if p_abort == "__continue__":
                continue
        elif _record_probe_backoff_outcome(backoff_map, rel, mtime_ns, success=True, now_ts=now_ts):
            backoff_dirty = True

        if write_sidecar and mi is not None and strm_file.exists():
            _preprobe_write_sidecar_if_needed(
                tgt,
                strm_file=strm_file,
                strm_root_resolved=strm_root_resolved,
                item_id=item_id,
                mi=mi,
                synced_at=synced_at,
                totals=totals,
                t_rep=t_rep,
            )

    if t_rep["probed"] > 0 and t_rep["probed_success"] == 0:
        t_rep["ok"] = False

    base_msg = (
        f"局部匹配 {t_rep['matched']} 项，预探测 {t_rep['probed_success']}/{t_rep['probed']} 项，"
        f"落盘侧车 {t_rep['sidecars_written']} 项"
    )
    t_rep["message"] = f"{aborted_reason}（{base_msg}）" if aborted_reason else base_msg
    if t_rep.get("write_failed"):
        t_rep.update(partial=True, failed_libraries=0, ok=t_rep["ok"] and t_rep["sidecars_written"] > 0)
        t_rep["message"] += f"，写入失败 {t_rep['write_failed']} 项"
    return t_rep, cancelled_midway, backoff_dirty


def _load_preprobe_db_snapshot(
    db: Session | None,
    *,
    session_bind: Any,
    strm_root_dir: str | None,
    config_override: dict[str, Any] | None,
) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    from app.db.session import session_scope

    def _read(sess: Session) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
        p_cfg = (
            normalize_playback_first_play_config(config_override, strict=False)
            if isinstance(config_override, dict)
            else load_playback_first_play_config(sess)
        )
        strm_cfg = load_effective_strm_config(sess)
        eff_root = str(strm_root_dir or strm_cfg.get("strm_root_dir") or "/strm").strip() or "/strm"
        rows = list(
            sess.execute(
                select(ExternalMediaTarget).where(
                    ExternalMediaTarget.enabled.is_(True),
                    ExternalMediaTarget.kind.in_(("emby", "jellyfin")),
                )
            )
            .scalars()
            .all()
        )
        t_snap = []
        for t in rows:
            extra = _parse_target_extra_config(t)
            t_snap.append(
                {
                    "id": int(t.id),
                    "kind": str(t.kind or "emby").strip().lower(),
                    "name": text(t.name) or f"{t.kind}-{t.id}",
                    "url": text(t.url).rstrip("/"),
                    "token": text(t.token),
                    "path_prefix": text(getattr(t, "path_prefix", "")),
                    "strm_path_map": extra.get("strm_path_map"),
                }
            )
        return p_cfg, eff_root, t_snap

    if db is not None:
        res = _read(db)
        try:
            db.commit()
        except Exception as exc:
            logger.debug("preprobe_recent_strm_items pre-net commit skipped: %s", mask_secrets(str(exc)))
        return res
    if session_bind is not None:
        with Session(session_bind) as tmp_db:
            return _read(tmp_db)
    with session_scope(auto_commit=False) as tmp_db:
        return _read(tmp_db)


def _acquire_preprobe_lock_cancellable(cancel_event: threading.Event | None) -> bool:
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if _PREPROBE_LOCK.acquire(timeout=0.5):
            return True


def _preprobe_skip_result(reason: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": True,
        "skipped": True,
        "reason": reason,
        "sha1_cache_hits": 0,
        "probed": 0,
        "probed_success": 0,
        "sidecars_written": 0,
        "targets": [],
    }
    out.update(extra)
    return out


def _wait_preprobe_delay(delay_sec: float, eff_skip_delay: bool, cancel_event: threading.Event | None) -> bool:
    if delay_sec > 0 and not eff_skip_delay:
        if cancel_event is not None:
            if cancel_event.wait(delay_sec):
                return True
        else:
            time.sleep(delay_sec)
    return bool(cancel_event is not None and cancel_event.is_set())


def preprobe_recent_strm_items(
    db: Session | None,
    *,
    changed_strm_paths: Sequence[str] | None = None,
    changed_dirs: Sequence[str] | None = None,
    changed_count: int | None = None,
    strm_root_dir: str | None = None,
    trigger: str = "post_ingest",
    timeout: int = 15,
    session_bind: Any = None,
    config_override: dict[str, Any] | None = None,
    skip_delay: bool | None = None,
    skip_sleep: bool | None = None,
    cancel_event: threading.Event | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """v2.60.0 Stage 2: STRM 入库后自动增量 MediaInfo 预探测（Emby + Jellyfin 双兼容，支持 cancel_event 0ms 取消与 GAP-12 失败退避）。"""
    from app.extensions.runtime.drive_op import PRIORITY_BACKGROUND, drive_op_priority

    cfg, eff_root_str, targets_snap = _load_preprobe_db_snapshot(
        db, session_bind=session_bind, strm_root_dir=strm_root_dir, config_override=config_override,
    )

    if not cfg.get("mediainfo_preprobe_enabled", False):
        return _preprobe_skip_result("disabled")

    max_trigger = max(1, int(cfg.get("max_changed_strm_trigger") or 50))
    max_batch = max(1, min(30, int(cfg.get("max_batch_items") or 15)))
    raw_delay = cfg.get("delay_seconds")
    delay_sec = max(0.0, float(10.0 if raw_delay is None else raw_delay))
    raw_i115 = cfg.get("interval_115_seconds")
    interval_115 = max(3.0, float(3.0 if raw_i115 is None else raw_i115))
    raw_iother = cfg.get("interval_other_seconds")
    interval_other = max(2.0, float(2.0 if raw_iother is None else raw_iother))
    write_sidecar = bool(cfg.get("write_sidecar_json", True))

    strm_root = Path(eff_root_str)
    strm_root_resolved = strm_root.resolve()
    candidate_rels = _collect_changed_strm_rels(
        strm_root,
        changed_strm_paths=changed_strm_paths,
        changed_dirs=changed_dirs,
        hard_cap=max_trigger,
    )
    eff_changed_count = max(int(changed_count or 0), len(candidate_rels))
    if eff_changed_count <= 0 or not candidate_rels:
        return _preprobe_skip_result("no_changed_strm")
    if eff_changed_count > max_trigger:
        return _preprobe_skip_result(
            "too_many_changed_strm",
            changed_count=eff_changed_count,
            max_changed_strm_trigger=max_trigger,
        )

    batch_rels = candidate_rels[:max_batch]
    in_testing = os.getenv("XXM_TESTING") == "1"
    eff_skip_delay = in_testing if skip_delay is None else bool(skip_delay)
    eff_skip_sleep = in_testing if skip_sleep is None else bool(skip_sleep)

    if _wait_preprobe_delay(delay_sec, eff_skip_delay, cancel_event):
        return _preprobe_skip_result("cancelled")

    totals = dict(probed_total=0, probed_success=0, sidecars_written=0, skipped_backoff=0)
    target_reports: list[dict[str, Any]] = []
    synced_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cancelled_midway = False
    force_backoff_reset = bool(force) or str(trigger or "").strip().lower() in ("manual", "manual_rescan")
    backoff_dirty = False
    now_ts = time.time()

    if not _acquire_preprobe_lock_cancellable(cancel_event):
        return _preprobe_skip_result("cancelled")

    try:
        from app.services.mediainfo_sha1_cache import try_preprobe_via_sha1_cache

        cached = try_preprobe_via_sha1_cache(strm_root, batch_rels, write_sidecar=write_sidecar, cancel_event=cancel_event)
        remaining_rels = [rel for rel in batch_rels if rel not in cached["hits"]]
        hits = len(cached["hits"])
        totals["sidecars_written"] = cached["sidecars_written"]
        totals["probed_success"] = hits
        counts = dict(sha1_cache_hits=hits, probed=hits, probed_success=hits, sidecars_written=cached["sidecars_written"])
        if cancel_event is not None and cancel_event.is_set():
            return _preprobe_skip_result("cancelled", **counts)
        if not remaining_rels or not targets_snap:
            if not hits:
                return _preprobe_skip_result("no_media_target")
            _, stats = _summarize_writes([], totals["sidecars_written"])
            stats["partial"] = bool(remaining_rels)
            return {
                "ok": True, "skipped": False, "reason": "", "targets": [], "skipped_backoff": 0, **counts, **stats,
                "trigger": trigger, "total_candidates": len(candidate_rels), "batch_limit": max_batch,
                "message": f"SHA1 缓存命中 {hits}/{len(batch_rels)} 项，落盘侧车 {totals['sidecars_written']} 项",
            }
        backoff_map = _load_fail_backoff_map()
        try:
            all_local_rels = local_strm_paths(strm_root)
        except OSError as exc:
            logger.warning("预探测无法建立本地 STRM 索引：%s", mask_secrets(str(exc)))
            return _preprobe_skip_result("local_index_failed", ok=False, message="无法完整读取本地媒体库目录", **counts)
        with drive_op_priority(PRIORITY_BACKGROUND):
            for tgt in targets_snap:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled_midway = True
                    break
                t_rep, t_cancelled, t_bo_dirty = _preprobe_single_target(
                    tgt,
                    batch_rels=remaining_rels,
                    all_local_rels=all_local_rels,
                    eff_root_str=eff_root_str,
                    strm_root=strm_root,
                    strm_root_resolved=strm_root_resolved,
                    timeout=timeout,
                    max_batch=max_batch,
                    interval_115=interval_115,
                    interval_other=interval_other,
                    eff_skip_sleep=eff_skip_sleep,
                    write_sidecar=write_sidecar,
                    synced_at=synced_at,
                    cancel_event=cancel_event,
                    force_backoff_reset=force_backoff_reset,
                    backoff_map=backoff_map,
                    now_ts=now_ts,
                    totals=totals,
                )
                backoff_dirty = backoff_dirty or t_bo_dirty
                target_reports.append(t_rep)
                if t_cancelled:
                    cancelled_midway = True
                    break
        if backoff_dirty:
            try:
                _save_fail_backoff_map(backoff_map)
            except Exception as bo_exc:
                logger.debug("preprobe save mediainfo_fail_backoff.json skipped: %s", bo_exc)
    finally:
        _PREPROBE_LOCK.release()
        from app.db.session import release_db_and_python_memory
        release_db_and_python_memory(bind=db.get_bind() if db is not None else session_bind)

    probed_total = totals["probed_total"] + hits
    probed_success = totals["probed_success"]
    sidecars_written = totals["sidecars_written"]

    if cancelled_midway and not target_reports:
        return _preprobe_skip_result("cancelled", probed=probed_total, probed_success=probed_success,
                                     sidecars_written=sidecars_written, sha1_cache_hits=hits, skipped_backoff=totals["skipped_backoff"])

    any_ok, stats = _summarize_writes(target_reports, sidecars_written)
    any_ok = any_ok or hits > 0
    if not any_ok:
        err_msgs = [str(t.get("message") or "").strip() for t in target_reports if not t.get("ok") and str(t.get("message") or "").strip()]
        top_message = "；".join(err_msgs[:3]) or "全部媒体库 MediaInfo 预探测失败"
    else:
        top_message = f"完成 {probed_success}/{probed_total} 项预探测，落盘侧车 {sidecars_written} 项"

    if any_ok and stats["partial"]:
        top_message += "，部分目标预探测未完成"
        if stats["write_failed"]:
            top_message += f"，写入失败 {stats['write_failed']} 项"
    return {
        "ok": any_ok,
        **stats,
        "skipped": False,
        "reason": "cancelled" if cancelled_midway else "",
        "message": top_message,
        "trigger": trigger,
        "total_candidates": len(candidate_rels),
        "batch_limit": max_batch,
        "sha1_cache_hits": hits,
        "probed": probed_total,
        "probed_success": probed_success,
        "sidecars_written": sidecars_written,
        "skipped_backoff": totals["skipped_backoff"],
        "targets": target_reports,
    }
