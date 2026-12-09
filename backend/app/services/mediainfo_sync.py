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

from collections import defaultdict
from datetime import datetime, timezone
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
from app.models.media_post import ExternalMediaTarget
from app.models.system_config import SystemConfig
from app.services import operation_logs
from app.services.dl302_strm import load_effective_strm_config
from app.services.emby_drift import local_strm_paths, suffix_index, text

logger = logging.getLogger(__name__)

_ITEM_TYPES = "Movie,Episode"
_PAGE = 500
_PROBE_INTERVAL_SECONDS = 1.5
PLAYBACK_FIRST_PLAY_CONFIG_KEY = "playback_first_play_config"
DEFAULT_PLAYBACK_FIRST_PLAY_CONFIG: dict[str, Any] = {
    "mediainfo_preprobe_enabled": True,
    "max_changed_strm_trigger": 50,
    "max_batch_items": 15,
    "delay_seconds": 10.0,
    "interval_115_seconds": 3.0,
    "interval_other_seconds": 2.0,
    "write_sidecar_json": True,
}
_PREPROBE_LOCK = threading.Lock()
_GENERIC_SEASON_DIR_RE = re.compile(
    r"^(?:season[\s._-]*\d*|s\d{1,3}|specials?|sp|ova|oad|extras?|第[0-9一二三四五六七八九十百]+季|特别篇|番外)$",
    re.IGNORECASE,
)
_EPISODE_FILE_RE = re.compile(r"(?:^|[\s._\-\[\(])(?:s\d{1,2}e\d{1,3}|ep?\d{1,3}|第\d{1,3}集)(?:$|[\s._\-\]\)])", re.IGNORECASE)
_TITLE_NOISE_TAG_RE = re.compile(r"\{[^}]*\}|\[[^\]]*\]|【[^】]*】|\(\s*(?:19|20)\d{2}\s*\)|（\s*(?:19|20)\d{2}\s*）")
_NAME_MAX_BYTES = 255


def normalize_playback_first_play_config(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    """规整并校验首播秒开 / 增量 MediaInfo 预探测配置（落 SystemConfig，零迁移）。"""
    out = dict(DEFAULT_PLAYBACK_FIRST_PLAY_CONFIG)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("playback_first_play_config 必须为 JSON 对象")
        return out

    def _parse_bool(key: str) -> bool:
        if key not in raw:
            return bool(out[key])
        val = raw[key]
        if isinstance(val, bool):
            return val
        if strict:
            raise ValueError(f"playback_first_play_config.{key} 必须为布尔值")
        if isinstance(val, str):
            low = val.strip().lower()
            if low in {"1", "true", "yes", "on"}:
                return True
            if low in {"0", "false", "no", "off"}:
                return False
        return bool(out[key])

    def _parse_int(key: str, lo: int, hi: int) -> int:
        if key not in raw or raw[key] is None:
            return int(out[key])
        val = raw[key]
        if isinstance(val, bool) or (strict and not isinstance(val, int)):
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为 {lo}-{hi} 之间的整数")
            return int(out[key])
        try:
            iv = int(val)
        except (TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为整数") from exc
            logger.debug("playback_first_play_config invalid int %s=%r: %s", key, val, exc)
            return int(out[key])
        if strict and (iv < lo or iv > hi):
            raise ValueError(f"playback_first_play_config.{key} 必须在 {lo}-{hi} 之间")
        return max(lo, min(hi, iv))

    def _parse_float(key: str, lo: float, hi: float) -> float:
        if key not in raw or raw[key] is None:
            return float(out[key])
        val = raw[key]
        if isinstance(val, bool) or (strict and not isinstance(val, (int, float))):
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为 {lo}-{hi} 之间的数值")
            return float(out[key])
        try:
            fv = float(val)
        except (TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为数值") from exc
            logger.debug("playback_first_play_config invalid float %s=%r: %s", key, val, exc)
            return float(out[key])
        if not math.isfinite(fv):
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为有限数值")
            return float(out[key])
        if strict and (fv < lo or fv > hi):
            raise ValueError(f"playback_first_play_config.{key} 必须在 {lo}-{hi} 之间")
        return round(max(lo, min(hi, fv)), 2)

    out["mediainfo_preprobe_enabled"] = _parse_bool("mediainfo_preprobe_enabled")
    out["write_sidecar_json"] = _parse_bool("write_sidecar_json")
    out["max_changed_strm_trigger"] = _parse_int("max_changed_strm_trigger", 1, 500)
    out["max_batch_items"] = _parse_int("max_batch_items", 1, 30)
    out["delay_seconds"] = _parse_float("delay_seconds", 0.0, 120.0)
    out["interval_115_seconds"] = _parse_float("interval_115_seconds", 3.0, 30.0)
    out["interval_other_seconds"] = _parse_float("interval_other_seconds", 2.0, 30.0)
    return out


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
        resp = requests.request(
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
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    start = 0
    sub_path = f"/Users/{user_id}/Items" if user_id else "/Items"
    while True:
        params: dict[str, Any] = {
            "Recursive": "true",
            "IncludeItemTypes": _ITEM_TYPES,
            "Fields": "Path,MediaSources,MediaStreams",
            "EnableImages": "false",
            "Limit": _PAGE,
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
        raw = resp.json()
        rows = raw.get("Items") if isinstance(raw, dict) else []
        rows = rows or []
        items.extend([r for r in rows if isinstance(r, dict)])
        total = int((raw or {}).get("TotalRecordCount") or 0) if isinstance(raw, dict) else 0
        start += len(rows)
        if not rows or start >= total or len(items) >= 20000:
            break
    return items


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
    media_sources_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """从 Emby 条目提取干净且可被 library_health._parse_mediainfo_file 原生解析的 mediainfo 字典。"""
    raw_sources = media_sources_override if media_sources_override is not None else item.get("MediaSources")
    sources = [s for s in (raw_sources or []) if isinstance(s, dict)]
    ms0 = sources[0] if sources else {}

    raw_streams = ms0.get("MediaStreams")
    if not isinstance(raw_streams, list) or not raw_streams:
        fallback_streams = item.get("MediaStreams")
        raw_streams = fallback_streams if isinstance(fallback_streams, list) else []
    streams = [s for s in raw_streams if isinstance(s, dict)]

    duration_s: float | None = None
    ticks = _try_float_pos(ms0.get("RunTimeTicks") or item.get("RunTimeTicks"))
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
        "Container": text(ms0.get("Container") or item.get("Container")) or None,
        "Size": size_bytes,
        "Bitrate": int(round(bit_rate)) if bit_rate is not None else None,
        "RunTimeTicks": int(round(duration_s * 10_000_000.0)) if duration_s is not None else None,
        "MediaStreams": sanitized_streams,
    }
    return {
        "source": "emby_sync",
        "bit_rate": int(round(bit_rate)) if bit_rate is not None else None,
        "duration": duration_s,
        "width": width,
        "height": height,
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "MediaSources": [sanitized_ms],
    }


def _match_emby_path_to_local_strm(
    emby_path: str,
    locs: list[str],
    local_set: set[str],
    suffix_idx: dict[str, str],
    parent_name_idx: dict[str, list[str]],
    basename_idx: dict[str, list[str]],
) -> str | None:
    norm = emby_path.replace("\\", "/")
    if not norm.lower().endswith(".strm"):
        return None
    for loc in locs:
        loc_norm = loc.replace("\\", "/").rstrip("/")
        if loc_norm and norm.startswith(loc_norm + "/"):
            rel = norm[len(loc_norm) + 1 :]
            if rel in local_set:
                return rel
            hit = suffix_idx.get(rel)
            if hit:
                return hit
    # 路径前缀不一致时，用逐级后缀精确匹配
    parts = [p for p in norm.split("/") if p]
    for i in range(len(parts)):
        cand = "/".join(parts[i:])
        hit = suffix_idx.get(cand)
        if hit:
            return hit
    # 兜底：同父目录+文件名唯一命中，或全库文件名唯一命中
    if len(parts) >= 2:
        pn_hits = parent_name_idx.get(f"{parts[-2]}/{parts[-1]}".lower()) or []
        if len(pn_hits) == 1:
            return pn_hits[0]
    if parts:
        bn_hits = basename_idx.get(parts[-1].lower()) or []
        if len(bn_hits) == 1:
            return bn_hits[0]
    return None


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


def _merge_mediainfo_fields(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """D-52: 对已存在但字段缺失的侧车按字段补全，保留原有自定义字段不粗暴覆盖。"""
    if not isinstance(existing, dict):
        filled = [k for k in ("bit_rate", "duration", "width", "height", "video_streams", "audio_streams", "subtitle_streams", "MediaSources") if incoming.get(k)]
        return dict(incoming), filled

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
        if incoming.get("synced_at"):
            merged["synced_at"] = incoming["synced_at"]
    return merged, filled


def _atomic_write_json(target_path: Path, payload: dict[str, Any], *, strm_root_resolved: Path) -> None:
    if len(target_path.name.encode("utf-8")) > _NAME_MAX_BYTES:
        raise ValueError(f"侧车文件名超过 {_NAME_MAX_BYTES} 字节上限：{target_path.name[:80]}")
    resolved_target = target_path.resolve()
    if not resolved_target.is_relative_to(strm_root_resolved):
        raise ValueError(f"目标路径越界：{target_path}")
    tmp_path = target_path.with_name(f".strmtmp.{secrets.token_hex(6)}")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o644)
    try:
        fp = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with fp as fh:
            fh.write(data)
        os.replace(tmp_path, target_path)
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


def sync_mediainfo_from_emby(
    db: Session | None = None,
    *,
    root: str = "/媒体库",
    overwrite: bool = False,
    probe_missing: bool = False,
    max_probe: int = 15,
    rescan_health: bool = True,
    dry_run: bool = False,
    timeout: int = 15,
    trigger: str = "manual",
    strm_root_override: str | None = None,
) -> dict[str, Any]:
    """从已启用的 Emby / Jellyfin 媒体库同步 MediaInfo 侧车文件（*-mediainfo.json），并可选立即刷新库健康报告。"""
    from app.db.session import session_scope

    t0 = time.monotonic()

    def _load_sync_snapshot(sess: Session) -> tuple[Path, list[dict[str, Any]]]:
        cfg = load_effective_strm_config(sess)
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
        return s_root, snap

    if db is not None:
        strm_root, targets_snap = _load_sync_snapshot(db)
    else:
        with session_scope(auto_commit=False) as sdb:
            strm_root, targets_snap = _load_sync_snapshot(sdb)

    strm_root_resolved = strm_root.resolve()
    local_set = local_strm_paths(strm_root)
    suffix_idx = suffix_index(local_set)
    parent_name_idx: dict[str, list[str]] = defaultdict(list)
    basename_idx: dict[str, list[str]] = defaultdict(list)
    for rel in local_set:
        parts = rel.split("/")
        if len(parts) >= 2:
            parent_name_idx[f"{parts[-2]}/{parts[-1]}".lower()].append(rel)
        if parts:
            basename_idx[parts[-1].lower()].append(rel)

    if not targets_snap:
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "strm_root": str(strm_root),
            "total_strm": len(local_set),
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
            "unmatched_strm": len(local_set),
            "rescanned": False,
            "targets": [],
            "unprobed_samples": [],
            "planned_samples": [],
            "message": "未找到启用中的 Emby/Jellyfin 媒体库目标，请先在「媒体库目标」中配置并启用后再试",
        }

    if not local_set:
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "strm_root": str(strm_root),
            "total_strm": 0,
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
            "unmatched_strm": 0,
            "rescanned": False,
            "targets": [],
            "unprobed_samples": [],
            "planned_samples": [],
            "message": f"本地 STRM 目录（{strm_root}）暂无 .strm 文件",
        }

    probe_budget = max(1, min(int(max_probe or 15), 30)) if (probe_missing and not dry_run) else 0
    probed_count = 0
    probed_success = 0
    written = 0
    created = 0
    merged_count = 0
    skipped_existing = 0
    incomplete_existing = 0
    would_create = 0
    would_merge = 0
    would_overwrite = 0
    planned_samples: list[dict[str, Any]] = []
    unprobed_rels: list[str] = []
    handled_rels: set[str] = set()
    target_reports: list[dict[str, Any]] = []
    synced_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    skip_sleep = os.getenv("XXM_TESTING") == "1"

    for tgt in targets_snap:
        t_entry: dict[str, Any] = {
            "target_id": tgt["id"],
            "kind": tgt["kind"],
            "name": tgt["name"],
            "ok": True,
            "matched": 0,
            "written": 0,
            "unprobed": 0,
            "message": "",
        }
        url = tgt["url"]
        token = tgt["token"]
        if not url or not token:
            t_entry.update({"ok": False, "message": "缺少媒体库地址或 API Token"})
            target_reports.append(t_entry)
            continue

        admin_uid: str | None = None
        admin_uid_loaded = False
        try:
            validate_outbound_url(url)
            libs = _emby_or_jellyfin_libraries(url, token, timeout)
        except Exception as exc:
            t_entry.update({"ok": False, "message": f"连接媒体库失败：{mask_secrets(str(exc))[:140]}"})
            target_reports.append(t_entry)
            continue

        if not libs:
            # 非管理员 Token 访问 VirtualFolders 降级为空时，回退用 /Users/Me 的 user_id 直接拉条目
            admin_uid_loaded = True
            try:
                admin_uid = _emby_pick_admin_user_id(url, token, timeout)
            except Exception as exc:
                t_entry.update({"ok": False, "message": f"获取媒体库用户失败：{mask_secrets(str(exc))[:140]}"})
                target_reports.append(t_entry)
                continue
            if not admin_uid:
                t_entry.update({"ok": False, "message": "无法读取媒体库列表且无法获取当前用户 ID"})
                target_reports.append(t_entry)
                continue
            libs = [{"id": "", "name": "default", "locations": []}]

        for lib in libs:
            locs = [loc.rstrip("/") for loc in (lib.get("locations") or []) if loc]
            try:
                items = _emby_items_with_media_sources(
                    url,
                    token,
                    str(lib.get("id") or "") or None,
                    timeout,
                    user_id=admin_uid,
                )
            except Exception as exc:
                logger.warning("读取媒体库条目失败 target=%s lib=%s err=%s", tgt["name"], lib.get("name"), mask_secrets(str(exc)))
                continue

            for item in items:
                emby_path = text(item.get("Path"))
                if not emby_path:
                    continue
                rel = _match_emby_path_to_changed_strm_strict(
                    emby_path,
                    locs,
                    local_set,
                    strm_root_dir=str(strm_root),
                    path_prefix=tgt.get("path_prefix") or "",
                    strm_path_map=tgt.get("strm_path_map"),
                ) or _match_emby_path_to_local_strm(
                    emby_path,
                    locs,
                    local_set,
                    suffix_idx,
                    parent_name_idx,
                    basename_idx,
                )
                if not rel or rel in handled_rels:
                    continue
                handled_rels.add(rel)
                t_entry["matched"] += 1

                strm_file = strm_root / rel
                sidecar_path = strm_file.with_name(f"{strm_file.stem}-mediainfo.json")
                sidecar_exists = sidecar_path.exists() and not sidecar_path.is_symlink()
                existing_dict: dict[str, Any] | None = None
                existing_has_bitrate = False
                if sidecar_exists:
                    existing_dict, existing_has_bitrate = _inspect_existing_sidecar(
                        sidecar_path,
                        strm_root_resolved=strm_root_resolved,
                    )
                    if not overwrite and existing_has_bitrate:
                        skipped_existing += 1
                        continue
                    if not existing_has_bitrate:
                        incomplete_existing += 1

                mi = _extract_emby_mediainfo(item)
                # D-52 ③: probe_missing 与 overwrite 解耦；无论新建还是已存在但缺 bit_rate，
                # 只要 Emby 缓存仍缺有效码率，即可在 probe_budget 内低频触发 Emby PlaybackInfo 探测。
                needs_probe = mi is None or not (_try_float_pos(mi.get("bit_rate")) or 0)
                if needs_probe and probe_missing and not dry_run and probed_count < probe_budget:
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
                            if probed_count > 0 and not skip_sleep:
                                time.sleep(_PROBE_INTERVAL_SECONDS)
                            probed_count += 1
                            try:
                                probed_sources = _emby_probe_item_media_sources(url, token, admin_uid, item_id, timeout)
                                probed_mi = _extract_emby_mediainfo(item, media_sources_override=probed_sources)
                                if probed_mi is not None and (mi is None or _try_float_pos(probed_mi.get("bit_rate"))):
                                    mi = probed_mi
                                    probed_success += 1
                            except Exception as exc:
                                logger.debug("emby playbackinfo probe failed item=%s err=%s", item_id, mask_secrets(str(exc)))

                if mi is None:
                    t_entry["unprobed"] += 1
                    unprobed_rels.append(rel)
                    continue

                mi["target_name"] = tgt["name"]
                mi["item_id"] = text(item.get("Id")) or None
                mi["synced_at"] = synced_at

                if sidecar_exists and not overwrite:
                    # D-52 ①: 已存在但缺码率 → 按字段补全而非覆盖跳过
                    final_payload, filled_fields = _merge_mediainfo_fields(existing_dict, mi)
                    if not filled_fields:
                        t_entry["unprobed"] += 1
                        unprobed_rels.append(rel)
                        continue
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
                        would_create += 1
                    elif action_kind == "merge":
                        would_merge += 1
                    else:
                        would_overwrite += 1
                    if len(planned_samples) < 15:
                        planned_samples.append(
                            {
                                "path": rel,
                                "action": action_kind,
                                "filled_fields": filled_fields,
                                "has_emby_bitrate": bool(_try_float_pos(mi.get("bit_rate"))),
                            }
                        )
                    continue

                try:
                    _atomic_write_json(sidecar_path, final_payload, strm_root_resolved=strm_root_resolved)
                    written += 1
                    if action_kind == "merge":
                        merged_count += 1
                    elif action_kind == "create":
                        created += 1
                    t_entry["written"] += 1
                except Exception as exc:
                    logger.warning("写入 mediainfo 侧车失败 path=%s err=%s", sidecar_path, exc)

        t_entry["message"] = f"匹配 {t_entry['matched']} 项，写入 {t_entry['written']} 项，媒体库未探测 {t_entry['unprobed']} 项"
        target_reports.append(t_entry)

    any_target_ok = any(bool(t.get("ok")) for t in target_reports)
    unmatched_strm = max(0, len(local_set) - len(handled_rels))
    rescanned = False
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

    parts_msg: list[str] = []
    if not any_target_ok:
        first_err = next((str(t.get("message") or "") for t in target_reports if not t.get("ok")), "无法连接媒体库")
        msg = f"同步 MediaInfo 失败：{first_err}"
    elif dry_run:
        parts_msg.append(f"预计新建 {would_create} 项")
        if would_merge:
            parts_msg.append(f"字段补全 {would_merge} 项")
        if would_overwrite:
            parts_msg.append(f"覆盖 {would_overwrite} 项")
        if skipped_existing:
            parts_msg.append(f"完整跳过 {skipped_existing} 项")
        if incomplete_existing:
            parts_msg.append(f"发现不完整侧车 {incomplete_existing} 项")
        if unprobed_rels:
            parts_msg.append(f"Emby 仍缺码率/未探测 {len(unprobed_rels)} 项")
        if unmatched_strm:
            parts_msg.append(f"Emby 未入库/未匹配 {unmatched_strm} 项")
        msg = "MediaInfo 预演（dry_run，未写入磁盘）：" + "，".join(parts_msg)
    else:
        if merged_count:
            parts_msg.append(f"写入 {written} 项（新建 {created} / 字段补全 {merged_count}）")
        else:
            parts_msg.append(f"新写入 {written} 项")
        if skipped_existing:
            parts_msg.append(f"已有完整跳过 {skipped_existing} 项")
        if incomplete_existing and merged_count < incomplete_existing:
            parts_msg.append(f"另有 {incomplete_existing - merged_count} 项不完整侧车待 Emby 探测")
        if probed_count:
            parts_msg.append(f"低频触发 Emby 探测 {probed_success}/{probed_count} 项成功")
        if unprobed_rels:
            parts_msg.append(f"Emby 尚未探测/缺码率 {len(unprobed_rels)} 项")
        if unmatched_strm:
            parts_msg.append(f"Emby 未入库/未匹配 {unmatched_strm} 项")
        if rescanned:
            parts_msg.append("已自动刷新健康报告")
        msg = "MediaInfo 同步完成：" + "，".join(parts_msg)

    duration_ms = int((time.monotonic() - t0) * 1000)
    if not dry_run:
        try:
            def _write_sync_oplog(wdb: Session) -> None:
                # 写入 strm_scrape 模块日志，避免污染 library_health 报告历史序列
                operation_logs.write_operation_log(
                    wdb,
                    module="strm_scrape",
                    action="sync_mediainfo",
                    status="success" if any_target_ok else "failed",
                    trigger=trigger,
                    target_type="library_health",
                    target_id=str(root),
                    target_name=f"MediaInfo 同步 ({root})",
                    summary=msg,
                    detail={
                        "total_strm": len(local_set),
                        "matched_emby": len(handled_rels),
                        "written": written,
                        "created": created,
                        "merged": merged_count,
                        "skipped_existing": skipped_existing,
                        "incomplete_existing": incomplete_existing,
                        "unprobed_in_emby": len(unprobed_rels),
                        "probed_count": probed_count,
                        "probed_success": probed_success,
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

    return {
        "ok": any_target_ok,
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


def _is_safe_full_rel_suffix(rel: str) -> bool:
    """判断相对路径是否自带剧名/影片目录上下文（拒绝裸文件名或仅 Season XX/S01E01.strm 退化匹配）。"""
    parts = [p for p in str(rel or "").split("/") if p]
    if len(parts) >= 3:
        return True
    if len(parts) == 2:
        return not bool(_GENERIC_SEASON_DIR_RE.match(parts[0]))
    return False


def _clean_media_search_title(raw_name: str) -> str:
    """剥离目录/文件名中的 (2023) / {tmdb-...} / [...] 等标注，提取净片名供 Emby/Jellyfin SearchTerm 检索。"""
    cleaned = _TITLE_NOISE_TAG_RE.sub(" ", str(raw_name or ""))
    cleaned = re.sub(r"[\s._]+", " ", cleaned).strip(" -_.")
    return cleaned


def _match_rel_candidate(
    rel_cand: str,
    rel_set: set[str],
    rel_lower_map: dict[str, list[str]],
    *,
    allow_safe_suffix: bool = False,
) -> str | None:
    cand = str(rel_cand or "").strip().replace("\\", "/").lstrip("/")
    if not cand:
        return None
    if cand in rel_set:
        return cand
    ci_hits = rel_lower_map.get(cand.lower()) or []
    if len(ci_hits) == 1:
        return ci_hits[0]
    if allow_safe_suffix and _is_safe_full_rel_suffix(cand):
        suffix = "/" + cand.lower()
        sub_hits = [r for r in rel_set if r.lower() == cand.lower() or r.lower().endswith(suffix)]
        if len(sub_hits) == 1:
            return sub_hits[0]
    return None


def _match_emby_path_to_changed_strm_strict(
    emby_path: str,
    locs: list[str],
    rel_set: set[str],
    *,
    strm_root_dir: str = "",
    path_prefix: str = "",
    strm_path_map: Any = None,
) -> str | None:
    """M-8 / A-M1: 增量预探测严格路径匹配，支持 strm_path_map 反向映射与子目录挂载唯一后缀匹配，彻底阻断跨剧投毒。"""
    norm = str(emby_path or "").replace("\\", "/")
    if not norm.lower().endswith(".strm"):
        return None
    norm_low = norm.lower()
    rel_lower_map: dict[str, list[str]] = defaultdict(list)
    for rel in rel_set:
        rel_lower_map[rel.lower()].append(rel)

    strm_root_norm = str(strm_root_dir or "").replace("\\", "/").rstrip("/")
    strm_root_low = strm_root_norm.lower()

    # 0) 优先按 strm_path_map（容器 STRM 路径 => 媒体服务器路径）反向映射回 strm_root 相对路径
    if strm_path_map:
        from app.services.media_post.refresh import parse_strm_path_map

        pairs = parse_strm_path_map(strm_path_map)
        # 按目标前缀长度降序匹配
        for src_local, dst_emby in sorted(pairs, key=lambda p: len(p[1]), reverse=True):
            dst_norm = str(dst_emby or "").replace("\\", "/").rstrip("/")
            src_norm = str(src_local or "").replace("\\", "/").rstrip("/")
            if not dst_norm:
                continue
            dst_low = dst_norm.lower()
            if norm_low.startswith(dst_low + "/"):
                tail = norm[len(dst_norm) + 1 :]
                mapped_local = f"{src_norm}/{tail}" if src_norm else f"/{tail}"
                mapped_low = mapped_local.lower()
                if strm_root_low and mapped_low.startswith(strm_root_low + "/"):
                    rel_from_map = mapped_local[len(strm_root_norm) + 1 :]
                    hit = _match_rel_candidate(rel_from_map, rel_set, rel_lower_map, allow_safe_suffix=True)
                    if hit:
                        return hit
                hit = _match_rel_candidate(tail, rel_set, rel_lower_map, allow_safe_suffix=True)
                if hit:
                    return hit

    # 1) 去除 Emby/Jellyfin 媒体库根路径或 path_prefix 前缀（兼容 Windows 路径大小写不敏感与子目录挂载）
    all_prefixes: list[str] = [str(loc or "").replace("\\", "/").rstrip("/") for loc in locs if str(loc or "").strip()]
    clean_prefix = str(path_prefix or "").replace("\\", "/").rstrip("/")
    if clean_prefix and clean_prefix not in all_prefixes:
        all_prefixes.append(clean_prefix)
    sorted_locs = sorted(all_prefixes, key=len, reverse=True)
    for loc_norm in sorted_locs:
        loc_low = loc_norm.lower()
        if loc_low and norm_low.startswith(loc_low + "/"):
            rel_from_loc = norm[len(loc_norm) + 1 :]
            hit = _match_rel_candidate(rel_from_loc, rel_set, rel_lower_map, allow_safe_suffix=True)
            if hit:
                return hit

    # 2) 容器挂载前缀不同时，仅允许完整匹配含剧名/影片目录在内的 rel 路径段（严禁退化到 basename_idx / parent_name_idx）
    matched_cands: list[str] = []
    for rel in rel_set:
        if not _is_safe_full_rel_suffix(rel):
            continue
        rel_low = rel.lower()
        if norm_low == rel_low or norm_low.endswith("/" + rel_low):
            matched_cands.append(rel)
    if len(matched_cands) == 1:
        return matched_cands[0]
    if len(matched_cands) > 1:
        # 最长完整路径段优先，且要求唯一最长
        matched_cands.sort(key=len, reverse=True)
        if len(matched_cands[0]) > len(matched_cands[1]):
            return matched_cands[0]
    return None


def _derive_phase2_lookup_targets(remaining_rels: list[str]) -> list[tuple[bool, str]]:
    """为阶段 1 未命中的老/原地替换条目提取去重后的 (is_series, clean_title) 检索目标。"""
    targets: list[tuple[bool, str]] = []
    seen: set[tuple[bool, str]] = set()
    for rel in remaining_rels:
        parts = [p for p in str(rel or "").split("/") if p]
        if not parts:
            continue
        filename = parts[-1]
        is_series = False
        raw_title = ""
        if len(parts) >= 3 and _GENERIC_SEASON_DIR_RE.match(parts[-2]):
            is_series = True
            raw_title = parts[-3]
        elif len(parts) >= 2 and _EPISODE_FILE_RE.search(Path(filename).stem):
            is_series = True
            raw_title = parts[-3] if (len(parts) >= 3 and _GENERIC_SEASON_DIR_RE.match(parts[-2])) else parts[-2]
        elif len(parts) >= 2:
            raw_title = parts[-2]
        else:
            raw_title = Path(filename).stem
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
    matched: list[tuple[str, dict[str, Any]]] = []
    matched_rels: set[str] = set()
    if not rel_set:
        return matched

    items_path = f"/Users/{user_id}/Items" if user_id else "/Items"

    def _consume_rows(rows: Any) -> None:
        for item in rows or []:
            if not isinstance(item, dict):
                continue
            emby_path = text(item.get("Path"))
            if not emby_path:
                continue
            rel = _match_emby_path_to_changed_strm_strict(
                emby_path,
                locations,
                rel_set,
                strm_root_dir=strm_root_dir,
                path_prefix=path_prefix,
                strm_path_map=strm_path_map,
            )
            if not rel or rel in matched_rels:
                continue
            matched_rels.add(rel)
            matched.append((rel, item))

    if cancel_event is not None and cancel_event.is_set():
        return matched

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
    _consume_rows(raw1.get("Items") if isinstance(raw1, dict) else [])
    if len(matched_rels) >= len(rel_set):
        return matched

    # 阶段 2（回退）：仅对阶段 1 未命中的老/原地替换条目按净片名回退检索
    remaining = [r for r in changed_rels if r not in matched_rels]
    lookup_targets = _derive_phase2_lookup_targets(remaining)
    queries_used = 0
    query_cap = max(1, int(max_queries or 15))

    for is_series, clean_title in lookup_targets:
        if len(matched_rels) >= len(rel_set) or queries_used >= query_cap:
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
                if len(matched_rels) >= len(rel_set) or queries_used >= query_cap:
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
                _consume_rows(raw_eps.get("Items") if isinstance(raw_eps, dict) else [])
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
            _consume_rows(raw_mov.get("Items") if isinstance(raw_mov, dict) else [])

    return matched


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
) -> dict[str, Any]:
    """v2.60.0 Stage 2: STRM 入库后自动增量 MediaInfo 预探测（Emby + Jellyfin 双兼容，支持 cancel_event 0ms 取消）。"""
    from app.db.session import session_scope
    from app.extensions.runtime.drive_op import PRIORITY_BACKGROUND, drive_op_priority

    def _read_db_snapshot(sess: Session) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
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
        cfg, eff_root_str, targets_snap = _read_db_snapshot(db)
        try:
            db.commit()
        except Exception as exc:
            logger.debug("preprobe_recent_strm_items pre-net commit skipped: %s", mask_secrets(str(exc)))
    elif session_bind is not None:
        with Session(session_bind) as tmp_db:
            cfg, eff_root_str, targets_snap = _read_db_snapshot(tmp_db)
    else:
        with session_scope(auto_commit=False) as tmp_db:
            cfg, eff_root_str, targets_snap = _read_db_snapshot(tmp_db)

    if not cfg.get("mediainfo_preprobe_enabled", True):
        return {
            "ok": True,
            "skipped": True,
            "reason": "disabled",
            "probed": 0,
            "probed_success": 0,
            "sidecars_written": 0,
            "targets": [],
        }

    if not targets_snap:
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_media_target",
            "probed": 0,
            "probed_success": 0,
            "sidecars_written": 0,
            "targets": [],
        }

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
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_changed_strm",
            "probed": 0,
            "probed_success": 0,
            "sidecars_written": 0,
            "targets": [],
        }
    if eff_changed_count > max_trigger:
        return {
            "ok": True,
            "skipped": True,
            "reason": "too_many_changed_strm",
            "changed_count": eff_changed_count,
            "max_changed_strm_trigger": max_trigger,
            "probed": 0,
            "probed_success": 0,
            "sidecars_written": 0,
            "targets": [],
        }

    batch_rels = candidate_rels[:max_batch]
    in_testing = os.getenv("XXM_TESTING") == "1"
    eff_skip_delay = in_testing if skip_delay is None else bool(skip_delay)
    eff_skip_sleep = in_testing if skip_sleep is None else bool(skip_sleep)

    if delay_sec > 0 and not eff_skip_delay:
        if cancel_event is not None:
            if cancel_event.wait(delay_sec):
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "cancelled",
                    "probed": 0,
                    "probed_success": 0,
                    "sidecars_written": 0,
                    "targets": [],
                }
        else:
            time.sleep(delay_sec)

    if cancel_event is not None and cancel_event.is_set():
        return {
            "ok": True,
            "skipped": True,
            "reason": "cancelled",
            "probed": 0,
            "probed_success": 0,
            "sidecars_written": 0,
            "targets": [],
        }

    probed_total = 0
    probed_success = 0
    sidecars_written = 0
    target_reports: list[dict[str, Any]] = []
    synced_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cancelled_midway = False

    acquired_lock = False
    while not acquired_lock:
        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": True,
                "skipped": True,
                "reason": "cancelled",
                "probed": 0,
                "probed_success": 0,
                "sidecars_written": 0,
                "targets": [],
            }
        acquired_lock = _PREPROBE_LOCK.acquire(timeout=0.5)

    try:
        with drive_op_priority(PRIORITY_BACKGROUND):
            for tgt in targets_snap:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled_midway = True
                    break
                t_rep: dict[str, Any] = {
                    "target_id": tgt["id"],
                    "kind": tgt["kind"],
                    "name": tgt["name"],
                    "ok": True,
                    "matched": 0,
                    "probed": 0,
                    "probed_success": 0,
                    "sidecars_written": 0,
                    "message": "",
                }
                url = tgt["url"]
                token = tgt["token"]
                if not url or not token:
                    t_rep.update({"ok": False, "message": "缺少媒体库地址或 API Token"})
                    target_reports.append(t_rep)
                    continue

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
                    target_reports.append(t_rep)
                    continue

                t_rep["matched"] = len(matched_items)
                consecutive_net_errors = 0
                aborted_reason = ""

                for rel, item in matched_items:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled_midway = True
                        break
                    # M-8: 每个媒体库 target 独立按 max_batch 计数，避免首个 target 耗尽配额饿死第二个 target
                    if t_rep["probed"] >= max_batch:
                        break
                    item_id = text(item.get("Id"))
                    if not item_id:
                        continue

                    mi = _extract_emby_mediainfo(item)
                    needs_probe = mi is None or not (_try_float_pos(mi.get("bit_rate")) or 0)
                    strm_file = strm_root / rel

                    if needs_probe:
                        if not admin_uid:
                            aborted_reason = (
                                f"无法获取媒体库用户 ID，中止预探测{('：' + admin_err) if admin_err else ''}"
                            )
                            t_rep["ok"] = False
                            logger.warning("preprobe aborted target=%s reason=%s", tgt["name"], aborted_reason)
                            break

                        drive_key = _detect_strm_drive_key(strm_file)
                        step_interval = interval_115 if drive_key == "115" else interval_other
                        # 跨多目标共享 115 / 网盘节流判定，避免双目标同时打爆同一网盘
                        if probed_total > 0 and not eff_skip_sleep:
                            if cancel_event is not None:
                                if cancel_event.wait(step_interval):
                                    cancelled_midway = True
                                    break
                            else:
                                time.sleep(step_interval)

                        probed_total += 1
                        t_rep["probed"] += 1
                        try:
                            probed_sources = _emby_probe_item_media_sources(url, token, admin_uid, item_id, timeout)
                            consecutive_net_errors = 0
                            probed_mi = _extract_emby_mediainfo(item, media_sources_override=probed_sources)
                            if probed_mi is not None and (mi is None or _try_float_pos(probed_mi.get("bit_rate")) is not None):
                                mi = probed_mi
                                probed_success += 1
                                t_rep["probed_success"] += 1
                        except requests.HTTPError as http_exc:
                            resp_obj = getattr(http_exc, "response", None)
                            http_status = int(getattr(resp_obj, "status_code", 0) or 0)
                            masked_err = mask_secrets(str(http_exc))[:140]
                            logger.warning(
                                "preprobe PlaybackInfo HTTP error target=%s item=%s status=%s err=%s",
                                tgt["name"],
                                item_id,
                                http_status,
                                masked_err,
                            )
                            if http_status in (401, 403, 429):
                                t_rep["ok"] = False
                                aborted_reason = f"PlaybackInfo 返回 HTTP {http_status}，已熔断中止"
                                break
                            consecutive_net_errors += 1
                            if consecutive_net_errors >= 2:
                                t_rep["ok"] = False
                                aborted_reason = f"PlaybackInfo 连续 {consecutive_net_errors} 次异常，已熔断中止"
                                break
                            continue
                        except Exception as exc:
                            masked_err = mask_secrets(str(exc))[:140]
                            consecutive_net_errors += 1
                            logger.warning(
                                "preprobe PlaybackInfo failed target=%s item=%s consecutive=%d err=%s",
                                tgt["name"],
                                item_id,
                                consecutive_net_errors,
                                masked_err,
                            )
                            if consecutive_net_errors >= 2:
                                t_rep["ok"] = False
                                aborted_reason = f"PlaybackInfo 连续 {consecutive_net_errors} 次超时/网络异常，已熔断中止"
                                break
                            continue

                    if write_sidecar and mi is not None and strm_file.exists():
                        sidecar_path = strm_file.with_name(f"{strm_file.stem}-mediainfo.json")
                        if len(sidecar_path.name.encode("utf-8")) > _NAME_MAX_BYTES:
                            logger.debug("preprobe sidecar name exceeds %d bytes, skipped: %s", _NAME_MAX_BYTES, sidecar_path.name[:80])
                            continue
                        if sidecar_path.is_symlink():
                            logger.debug("preprobe skip symlink sidecar path=%s", sidecar_path)
                            continue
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
                        if (not existing_complete) or strm_newer:
                            mi["target_name"] = tgt["name"]
                            mi["item_id"] = item_id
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
                            if should_write:
                                try:
                                    _atomic_write_json(sidecar_path, final_payload, strm_root_resolved=strm_root_resolved)
                                    sidecars_written += 1
                                    t_rep["sidecars_written"] += 1
                                except Exception as exc:
                                    logger.debug("preprobe write sidecar skipped path=%s err=%s", sidecar_path, mask_secrets(str(exc)))

                if t_rep["probed"] > 0 and t_rep["probed_success"] == 0:
                    t_rep["ok"] = False

                base_msg = (
                    f"局部匹配 {t_rep['matched']} 项，预探测 {t_rep['probed_success']}/{t_rep['probed']} 项，"
                    f"落盘侧车 {t_rep['sidecars_written']} 项"
                )
                t_rep["message"] = f"{aborted_reason}（{base_msg}）" if aborted_reason else base_msg
                target_reports.append(t_rep)
    finally:
        _PREPROBE_LOCK.release()

    if cancelled_midway and not target_reports:
        return {
            "ok": True,
            "skipped": True,
            "reason": "cancelled",
            "probed": probed_total,
            "probed_success": probed_success,
            "sidecars_written": sidecars_written,
            "targets": target_reports,
        }

    any_ok = any(bool(t.get("ok")) for t in target_reports)
    if not any_ok:
        err_msgs = [str(t.get("message") or "").strip() for t in target_reports if not t.get("ok") and str(t.get("message") or "").strip()]
        top_message = "；".join(err_msgs[:3]) or "全部媒体库 MediaInfo 预探测失败"
    else:
        top_message = f"完成 {probed_success}/{probed_total} 项预探测，落盘侧车 {sidecars_written} 项"

    return {
        "ok": any_ok,
        "skipped": False,
        "reason": "cancelled" if cancelled_midway else "",
        "message": top_message,
        "trigger": trigger,
        "total_candidates": len(candidate_rels),
        "batch_limit": max_batch,
        "probed": probed_total,
        "probed_success": probed_success,
        "sidecars_written": sidecars_written,
        "targets": target_reports,
    }
