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
            "strm_root": str(strm_root),
            "total_strm": len(local_set),
            "matched_emby": 0,
            "written": 0,
            "skipped_existing": 0,
            "unprobed_in_emby": 0,
            "probed_count": 0,
            "probed_success": 0,
            "unmatched_strm": len(local_set),
            "rescanned": False,
            "targets": [],
            "unprobed_samples": [],
            "message": "未找到启用中的 Emby 媒体库目标，请先在「媒体库目标」中配置并启用 Emby 后再试",
        }

    if not local_set:
        return {
            "ok": True,
            "strm_root": str(strm_root),
            "total_strm": 0,
            "matched_emby": 0,
            "written": 0,
            "skipped_existing": 0,
            "unprobed_in_emby": 0,
            "probed_count": 0,
            "probed_success": 0,
            "unmatched_strm": 0,
            "rescanned": False,
            "targets": [],
            "unprobed_samples": [],
            "message": f"本地 STRM 目录（{strm_root}）暂无 .strm 文件",
        }

    # 释放读事务后再执行外部网络请求
    try:
        db.commit()
    except Exception as exc:
        logger.debug("sync_mediainfo_from_emby pre-net rollback: %s", exc)
        db.rollback()

    probe_budget = max(1, min(int(max_probe or 15), 30)) if probe_missing else 0
    probed_count = 0
    probed_success = 0
    written = 0
    skipped_existing = 0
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
                if sidecar_path.exists() and not overwrite:
                    skipped_existing += 1
                    continue

                mi = _extract_emby_mediainfo(item)
                if mi is None and probe_missing and probed_count < probe_budget:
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
                                mi = _extract_emby_mediainfo(item, media_sources_override=probed_sources)
                                if mi is not None:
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
                try:
                    _atomic_write_json(sidecar_path, mi, strm_root_resolved=strm_root_resolved)
                    written += 1
                    t_entry["written"] += 1
                except Exception as exc:
                    logger.warning("写入 mediainfo 侧车失败 path=%s err=%s", sidecar_path, exc)

        t_entry["message"] = f"匹配 {t_entry['matched']} 项，写入 {t_entry['written']} 项，Emby 未探测 {t_entry['unprobed']} 项"
        target_reports.append(t_entry)

    any_target_ok = any(bool(t.get("ok")) for t in target_reports)
    unmatched_strm = max(0, len(local_set) - len(handled_rels))
    rescanned = False
    if rescan_health and written > 0:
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
    else:
        parts_msg.append(f"新写入 {written} 项")
        if skipped_existing:
            parts_msg.append(f"已有跳过 {skipped_existing} 项")
        if probed_count:
            parts_msg.append(f"低频触发 Emby 探测 {probed_success}/{probed_count} 项成功")
        if unprobed_rels:
            parts_msg.append(f"Emby 尚未探测 {len(unprobed_rels)} 项")
        if unmatched_strm:
            parts_msg.append(f"Emby 未入库/未匹配 {unmatched_strm} 项")
        if rescanned:
            parts_msg.append("已自动刷新健康报告")
        msg = "MediaInfo 同步完成：" + "，".join(parts_msg)

    duration_ms = int((time.monotonic() - t0) * 1000)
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
                "skipped_existing": skipped_existing,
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
        "strm_root": str(strm_root),
        "total_strm": len(local_set),
        "matched_emby": len(handled_rels),
        "written": written,
        "skipped_existing": skipped_existing,
        "unprobed_in_emby": len(unprobed_rels),
        "probed_count": probed_count,
        "probed_success": probed_success,
        "unmatched_strm": unmatched_strm,
        "rescanned": rescanned,
        "targets": target_reports,
        "unprobed_samples": unprobed_rels[:10],
        "message": msg,
    }
