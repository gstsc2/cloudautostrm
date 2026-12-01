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
import os
from pathlib import Path
import time
from typing import Any

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import mask_secrets, validate_outbound_url
from app.models.media_post import ExternalMediaTarget
from app.services import operation_logs
from app.services.dl302_strm import load_effective_strm_config
from app.services.emby_drift import _emby_libraries, _local_strm_paths, _suffix_index, _text

logger = logging.getLogger(__name__)

_ITEM_TYPES = "Movie,Episode"
_PAGE = 500
_PROBE_INTERVAL_SECONDS = 1.5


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


def _emby_items_with_media_sources(url: str, token: str, library_id: str, timeout: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    start = 0
    while True:
        resp = requests.get(
            f"{url}/emby/Items",
            params={
                "ParentId": library_id,
                "Recursive": "true",
                "IncludeItemTypes": _ITEM_TYPES,
                "Fields": "Path,MediaSources,MediaStreams",
                "EnableImages": "false",
                "Limit": _PAGE,
                "StartIndex": start,
            },
            headers={"X-Emby-Token": token},
            timeout=(min(8, timeout), timeout),
            allow_redirects=False,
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
    resp = requests.get(
        f"{url}/emby/Users",
        headers={"X-Emby-Token": token},
        timeout=(min(8, timeout), timeout),
        allow_redirects=False,
    )
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list) or not rows:
        return None
    for u in rows:
        if isinstance(u, dict) and isinstance(u.get("Policy"), dict) and u["Policy"].get("IsAdministrator"):
            uid = _text(u.get("Id"))
            if uid:
                return uid
    for u in rows:
        if isinstance(u, dict):
            uid = _text(u.get("Id"))
            if uid:
                return uid
    return None


def _emby_probe_item_media_sources(
    url: str,
    token: str,
    user_id: str,
    item_id: str,
    timeout: int,
) -> list[dict[str, Any]]:
    resp = requests.post(
        f"{url}/emby/Items/{item_id}/PlaybackInfo",
        params={"UserId": user_id},
        json={"AutoOpenLiveStream": False, "IsPlayback": False},
        headers={"X-Emby-Token": token},
        timeout=(min(8, timeout), max(timeout, 25)),
        allow_redirects=False,
    )
    resp.raise_for_status()
    payload = resp.json() if resp.text else {}
    sources = payload.get("MediaSources") if isinstance(payload, dict) else None
    if isinstance(sources, list) and sources:
        return [s for s in sources if isinstance(s, dict)]

    # 部分 Emby 版本 PlaybackInfo 后需回查条目详情取更新后的 MediaSources
    r2 = requests.get(
        f"{url}/emby/Users/{user_id}/Items/{item_id}",
        params={"Fields": "MediaSources,MediaStreams"},
        headers={"X-Emby-Token": token},
        timeout=(min(8, timeout), timeout),
        allow_redirects=False,
    )
    r2.raise_for_status()
    d2 = r2.json() if r2.text else {}
    s2 = d2.get("MediaSources") if isinstance(d2, dict) else None
    if isinstance(s2, list):
        return [s for s in s2 if isinstance(s, dict)]
    return []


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
        st_type = _text(s.get("Type"))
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
                    "codec": _text(s.get("Codec")) or None,
                    "width": w,
                    "height": h,
                    "bit_rate": _try_float_pos(s.get("BitRate")),
                }
            )
        elif low_type == "audio":
            audio_streams.append(
                {
                    "codec": _text(s.get("Codec")) or None,
                    "language": _text(s.get("Language")) or None,
                    "channels": _try_int_pos(s.get("Channels")),
                    "display_title": _text(s.get("DisplayTitle")) or None,
                }
            )
        elif low_type == "subtitle":
            subtitle_streams.append(
                {
                    "codec": _text(s.get("Codec")) or None,
                    "language": _text(s.get("Language")) or None,
                    "display_title": _text(s.get("DisplayTitle") or s.get("Title")) or None,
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
        "Container": _text(ms0.get("Container") or item.get("Container")) or None,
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


def _inspect_existing_sidecar(sidecar_path: Path) -> tuple[dict[str, Any] | None, bool]:
    """D-52: 复用 library_health._parse_mediainfo_file 同口径检查现有侧车是否具备有效 bit_rate。"""
    if not sidecar_path.exists():
        return None, False
    try:
        raw = json.loads(sidecar_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception as exc:
        logger.debug("inspect existing mediainfo json failed path=%s err=%s", sidecar_path, exc)
        return None, False
    existing_dict = raw if isinstance(raw, dict) else None
    from app.services.library_health import _parse_mediainfo_file

    parsed = _parse_mediainfo_file(sidecar_path)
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
    resolved_target = target_path.resolve()
    if not resolved_target.is_relative_to(strm_root_resolved):
        raise ValueError(f"目标路径越界：{target_path}")
    tmp_path = target_path.with_name(f".{target_path.name}.tmp.{os.getpid()}")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path.write_text(data, encoding="utf-8")
    os.replace(tmp_path, target_path)


def sync_mediainfo_from_emby(
    db: Session,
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
    """从已启用的 Emby 媒体库同步 MediaInfo 侧车文件（*-mediainfo.json），并可选立即刷新库健康报告。"""
    t0 = time.monotonic()
    cfg = load_effective_strm_config(db)
    strm_root = Path(str(strm_root_override or cfg.get("strm_root_dir") or "/strm"))
    strm_root_resolved = strm_root.resolve()
    local_set = _local_strm_paths(strm_root)
    suffix_idx = _suffix_index(local_set)
    parent_name_idx: dict[str, list[str]] = defaultdict(list)
    basename_idx: dict[str, list[str]] = defaultdict(list)
    for rel in local_set:
        parts = rel.split("/")
        if len(parts) >= 2:
            parent_name_idx[f"{parts[-2]}/{parts[-1]}".lower()].append(rel)
        if parts:
            basename_idx[parts[-1].lower()].append(rel)

    target_rows = list(
        db.execute(
            select(ExternalMediaTarget).where(
                ExternalMediaTarget.enabled.is_(True),
                ExternalMediaTarget.kind == "emby",
            )
        )
        .scalars()
        .all()
    )
    # 事务内先提取纯内存快照，避免网络 I/O 期间长占数据库事务
    targets_snap = [
        {
            "id": int(t.id),
            "name": _text(t.name) or f"Emby-{t.id}",
            "url": _text(t.url).rstrip("/"),
            "token": _text(t.token),
        }
        for t in target_rows
    ]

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
            "message": "未找到启用中的 Emby 媒体库目标，请先在「媒体库目标」中配置并启用 Emby 后再试",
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

    # 释放读事务后再执行外部网络请求
    try:
        db.commit()
    except Exception as exc:
        logger.debug("sync_mediainfo_from_emby pre-net rollback: %s", exc)
        db.rollback()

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
            t_entry.update({"ok": False, "message": "缺少 Emby 地址或 API Token"})
            target_reports.append(t_entry)
            continue

        try:
            validate_outbound_url(url)
            libs = _emby_libraries(url, token, timeout)
        except Exception as exc:
            t_entry.update({"ok": False, "message": f"连接 Emby 失败：{mask_secrets(str(exc))[:140]}"})
            target_reports.append(t_entry)
            continue

        admin_uid: str | None = None
        admin_uid_loaded = False

        for lib in libs:
            locs = [loc.rstrip("/") for loc in (lib.get("locations") or []) if loc]
            try:
                items = _emby_items_with_media_sources(url, token, str(lib["id"]), timeout)
            except Exception as exc:
                logger.warning("读取 Emby 媒体库条目失败 target=%s lib=%s err=%s", tgt["name"], lib.get("name"), exc)
                continue

            for item in items:
                emby_path = _text(item.get("Path"))
                if not emby_path:
                    continue
                rel = _match_emby_path_to_local_strm(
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
                sidecar_exists = sidecar_path.exists()
                existing_dict: dict[str, Any] | None = None
                existing_has_bitrate = False
                if sidecar_exists:
                    existing_dict, existing_has_bitrate = _inspect_existing_sidecar(sidecar_path)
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
                    item_id = _text(item.get("Id"))
                    if item_id:
                        if not admin_uid_loaded:
                            admin_uid_loaded = True
                            try:
                                admin_uid = _emby_pick_admin_user_id(url, token, timeout)
                            except Exception as exc:
                                logger.warning("获取 Emby 用户列表失败 target=%s err=%s", tgt["name"], exc)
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
                                logger.debug("emby playbackinfo probe failed item=%s err=%s", item_id, exc)

                if mi is None:
                    t_entry["unprobed"] += 1
                    unprobed_rels.append(rel)
                    continue

                mi["target_name"] = tgt["name"]
                mi["item_id"] = _text(item.get("Id")) or None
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

        t_entry["message"] = f"匹配 {t_entry['matched']} 项，写入 {t_entry['written']} 项，Emby 未探测 {t_entry['unprobed']} 项"
        target_reports.append(t_entry)

    any_target_ok = any(bool(t.get("ok")) for t in target_reports)
    unmatched_strm = max(0, len(local_set) - len(handled_rels))
    rescanned = False
    if rescan_health and written > 0 and not dry_run:
        try:
            from app.services import library_health as health_service

            report = health_service.scan_library_health(
                db,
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
                db,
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
            db.commit()
            rescanned = True
        except Exception as exc:
            logger.warning("补齐 mediainfo 后自动重扫媒体库健康失败: %s", exc)
            db.rollback()

    parts_msg: list[str] = []
    if not any_target_ok:
        first_err = next((str(t.get("message") or "") for t in target_reports if not t.get("ok")), "无法连接 Emby")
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
            # 写入 strm_scrape 模块日志，避免污染 library_health 报告历史序列
            operation_logs.write_operation_log(
                db,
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
            db.commit()
        except Exception as exc:
            logger.debug("sync_mediainfo_from_emby write op_log failed: %s", exc)
            db.rollback()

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
