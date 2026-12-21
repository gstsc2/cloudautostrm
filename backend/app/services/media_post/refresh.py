"""整理后处理链：刷新自建「外部媒体库」目标（Emby / Plex / 飞牛影视）。

要点：
- 目标配置自带 url/token，所以这里**直接构造媒体服务器驱动类**（`app.services.media_post.drivers.{emby,plex,fnv,fnv_refresh_v2}`），
  不走 PluginRegistry（插件注册中心那套要求把凭据写进全局插件配置，和「一个目标一份凭据」冲突）。
- 每次「测试连接」与「刷新」都写一行 `MediaRefreshLog`；插件抛异常一律翻译成
  `success=False` + `last_error`，绝不 500、也绝不让整理 run 失败。
- Plex 的 `refresh(folder_path)` 依赖 `_libraries` 缓存，构造后必须自己灌一次
  `plugin._libraries = plugin._get_libraries()`。
- 已知限制：飞牛影视插件的签名/登录需要 username / password / secret_string / api_key 四个字段，
  而 `ExternalMediaTarget` 的最小字段集只存 url + token。因此 fnv 目标只能用「已有 token + 媒体库 guid」
  直接调 scan 接口；缺签名时会拿到服务器报错（记进 last_error），不会伪造成功。
"""

from __future__ import annotations

from contextlib import nullcontext
import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

import requests
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, raiseload

from app.db.session import session_from_db

from app.services.coordinate_broker import (
    _apply_prefix, _norm_path, apply_strm_path_mapping, folder_locations, parse_strm_path_map,
    selected_virtual_folders, precheck_media_refresh, recommend_virtual_folder_mapping, safe_reason, target_extra as _parse_extra_config,
)
from app.services.media_post.drivers.emby import Emby
from app.services.media_post.drivers.fnv import Fnv
from app.services.media_post.drivers.fnv_refresh_v2 import Fnv_refresh_v2
from app.services.media_post.drivers.plex import Plex
from app.models.media_post import ExternalMediaTarget, MediaRefreshLog

logger = logging.getLogger(__name__)

_TRIGGER_MANUAL = "manual"
_TRIGGER_POST_PROCESS = "post_process"

# 只保留最近这么多条日志时的默认上限（API 层自己还会再截断）
_DEFAULT_LOG_LIMIT = 50


class MediaTargetConfigError(RuntimeError):
    """目标配置不足以发起请求（缺字段 / 类型不支持）。"""


# ---------------------------------------------------------------- 工具


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _dump(detail: Any) -> str | None:
    if detail is None:
        return None
    try:
        return json.dumps(detail, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - 理论上不会发生
        return str(detail)


def _log_line(log: list[str] | None, message: str) -> None:
    if log is not None:
        log.append(safe_reason(message, 2000))


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- 插件构造


def _has_fnv_v2_creds(target: ExternalMediaTarget) -> bool:
    extra = _parse_extra_config(target)
    return bool(
        _text(getattr(target, "username", ""))
        or _text(getattr(target, "password", ""))
        or _text(getattr(target, "secret", ""))
        or _text(getattr(target, "api_key", ""))
        or extra.get("use_v2")
        or extra.get("fnv_token")
        or extra.get("long_token")
    )


def build_plugin(target: ExternalMediaTarget) -> Any:
    """按目标行构造对应的插件实例（构造过程本身就是要的一次连通性探测）。"""
    kind = _text(getattr(target, "kind", "")).lower()
    url = _text(getattr(target, "url", ""))
    token = _text(getattr(target, "token", ""))
    prefix = _norm_path(getattr(target, "path_prefix", ""))
    library = _text(getattr(target, "library_id_or_path", ""))

    if kind not in ("emby", "plex", "fnv"):
        raise MediaTargetConfigError(f"不支持的媒体库类型：{kind or '(空)'}")
    if not url:
        raise MediaTargetConfigError("缺少服务器地址 url")
    from app.core.net_safety import validate_outbound_url

    try:
        validate_outbound_url(url)
    except ValueError as exc:
        raise MediaTargetConfigError(safe_reason(exc)) from exc

    if kind == "emby":
        if not token:
            raise MediaTargetConfigError("Emby 目标缺少 token")
        return Emby(url=url, token=token)

    if kind == "plex":
        if not token:
            raise MediaTargetConfigError("Plex 目标缺少 token")
        plugin = Plex(url=url, token=token, quark_root_path=prefix or "/")
        try:
            plugin._libraries = plugin._get_libraries()
        except Exception as exc:  # 缓存失败不致命，refresh() 会按无库处理
            logger.warning("Plex 取媒体库列表失败 target=%s: %s", getattr(target, "id", None), safe_reason(exc))
            plugin._libraries = []
        return plugin

    # fnv：若配了用户名/密码/签名密钥或 v2 参数，走完整协议 Fnv_refresh_v2（支持自动提签名 + 账密登录 + 文件夹刷新）；
    # 否则保留轻量 Fnv 构造（兼容旧配置和单测 stub）。
    if _has_fnv_v2_creds(target):
        extra = _parse_extra_config(target)
        return Fnv_refresh_v2(
            endpoint=url,
            username=_text(getattr(target, "username", "")),
            password=_text(getattr(target, "password", "")),
            mount_dir=prefix or library or "/",
            remove_useless_wait=int(extra.get("remove_useless_wait", 180) or 180),
            token=_text(extra.get("fnos_token", "")),
            long_token=_text(extra.get("long_token", "")),
            secret=_text(getattr(target, "secret", "")),
            api_key=_text(getattr(target, "api_key", "")),
            fnv_token=_text(extra.get("fnv_token", "")) or token,
        )

    return Fnv(
        base_url=url,
        app_name="trimemedia-web",
        username="",
        password="",
        secret_string="",
        api_key="",
        token=token or None,
    )


def _plugin_is_active(plugin: Any) -> bool:
    return bool(getattr(plugin, "is_active", False))


# ---------------------------------------------------------------- 探测 / 刷新（不落库）


def probe_target(target: ExternalMediaTarget, *, strm_root_dir: str | None = None) -> dict[str, Any]:
    """测试连接：返回 `{ok, message, detail}`。异常/失败都翻译成 ok=False。"""
    try:
        plugin = build_plugin(target)
    except MediaTargetConfigError as exc:
        return {"ok": False, "message": safe_reason(exc), "detail": None}
    except Exception as exc:  # 插件构造里也可能抛（网络库/参数错误）
        logger.warning("外部媒体库目标构造异常 target=%s: %s", getattr(target, "id", None), safe_reason(exc))
        return {"ok": False, "message": f"插件初始化异常：{safe_reason(exc)}", "detail": {"error": safe_reason(exc)}}

    kind = _text(getattr(target, "kind", "")).lower()
    try:
        if kind == "fnv":
            if isinstance(plugin, Fnv_refresh_v2):
                payload = plugin._request("GET", f"{Fnv_refresh_v2.API_PREFIX}/mdb/list")
            else:
                payload = plugin._make_request("get", Fnv.API_MDB_LIST)
            names: list[str] = []
            if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                names = [_text(row.get("name")) for row in payload["data"] if isinstance(row, dict)][:20]
            ok = bool(names) or (isinstance(payload, dict) and payload.get("code") == 0)
            message = "连接成功" if ok else "连接失败（检查用户名密码 / token / 签名配置）"
            return {"ok": ok, "message": message, "detail": {"libraries": names} if names else None}

        ok = _plugin_is_active(plugin)
        message = "连接成功" if ok else "连接失败（检查 url / token 是否可访问）"
        detail: dict[str, Any] = {"plugin": plugin.__class__.__name__, "url": _text(getattr(target, "url", ""))}
        if ok and kind == "emby":
            # v2.50.0 (优化 #3): 测试连接时自动拉取 Emby/Jellyfin VirtualFolders 并自检 STRM 路径映射是否命中媒体库根目录
            try:
                lib_res = list_remote_libraries(target)
                if lib_res.get("ok"):
                    locs: list[str] = []
                    for lib in lib_res.get("libraries") or []:
                        for lp in lib.get("paths") or []:
                            np = _norm_path(lp)
                            if np and np not in locs:
                                locs.append(np)
                    detail["virtual_folder_locations"] = locs
                    extra = _parse_extra_config(target)
                    eff_root = _norm_path(strm_root_dir) or "/strm"
                    sample_mapped = apply_strm_path_mapping(
                        eff_root,
                        strm_root_dir=eff_root,
                        path_prefix=getattr(target, "path_prefix", None),
                        strm_path_map=extra.get("strm_path_map"),
                    )
                    detail["sample_mapped_path"] = sample_mapped
                    if locs and not any(
                        sample_mapped == loc
                        or sample_mapped.startswith(loc.rstrip("/") + "/")
                        or loc.startswith(sample_mapped.rstrip("/") + "/")
                        for loc in locs
                    ):
                        detail["mapping_warning"] = (
                            f"映射根路径 {sample_mapped} 未匹配到媒体库目录（{', '.join(locs[:4])}），"
                            "请核对「STRM 路径替换映射」或「路径前缀」，避免 Emby 返回 204 却未实际扫描"
                        )
                        message = "连接成功（告警：未命中 Emby 媒体库路径映射，请配置路径前缀或 STRM 路径映射）"
            except Exception as probe_lib_exc:
                logger.debug("probe_target virtual folders check skipped: %s", safe_reason(probe_lib_exc))
        return {"ok": ok, "message": message, "detail": detail}
    except Exception as exc:
        logger.warning("外部媒体库连接测试异常 target=%s: %s", getattr(target, "id", None), safe_reason(exc))
        return {"ok": False, "message": f"连接测试异常：{safe_reason(exc)}", "detail": {"error": safe_reason(exc)}}


def list_remote_libraries(target: ExternalMediaTarget) -> dict[str, Any]:
    """拉取远端媒体服务器的媒体库列表（Emby / Plex / 飞牛影视），供前端多选配置。"""
    kind = _text(getattr(target, "kind", "")).lower()
    url = _text(getattr(target, "url", "")).rstrip("/")
    token = _text(getattr(target, "token", ""))

    try:
        if kind == "emby":
            if not url or not token:
                return {"ok": False, "libraries": [], "message": "Emby 目标缺少 url 或 token"}
            from app.core.net_safety import validate_outbound_url

            validate_outbound_url(url)
            resp = requests.get(
                f"{url}/emby/Library/VirtualFolders",
                headers={"X-Emby-Token": token},
                timeout=10,
                allow_redirects=False,
            )
            if resp.status_code == 404:
                resp = requests.get(
                    f"{url}/Library/VirtualFolders",
                    headers={"X-Emby-Token": token},
                    timeout=10,
                    allow_redirects=False,
                )
            resp.raise_for_status()
            raw = resp.json()
            rows = raw if isinstance(raw, list) else (raw.get("Items") if isinstance(raw, dict) else [])
            libs = [
                {
                    "id": _text(item.get("ItemId") or item.get("Id")),
                    "name": _text(item.get("Name")),
                    "type": _text(item.get("CollectionType") or ""),
                    "paths": [str(p) for p in (item.get("Locations") or []) if p],
                }
                for item in (rows or [])
                if isinstance(item, dict) and _text(item.get("ItemId") or item.get("Id"))
            ]
            return {"ok": True, "libraries": libs, "message": f"已获取 {len(libs)} 个 Emby 媒体库"}

        if kind == "plex":
            plugin = build_plugin(target)
            raw_libs = getattr(plugin, "_libraries", None) or []
            libs = [
                {
                    "id": _text(item.get("key") or item.get("id")),
                    "name": _text(item.get("title") or item.get("name")),
                    "type": _text(item.get("type") or ""),
                    "paths": [str(p) for p in (item.get("locations") or item.get("paths") or []) if p],
                }
                for item in raw_libs
                if isinstance(item, dict)
            ]
            return {"ok": True, "libraries": libs, "message": f"已获取 {len(libs)} 个 Plex 媒体库"}

        if kind == "fnv":
            plugin = build_plugin(target)
            if isinstance(plugin, Fnv_refresh_v2):
                payload = plugin._request("GET", f"{Fnv_refresh_v2.API_PREFIX}/mdb/list")
            else:
                payload = plugin._make_request("get", Fnv.API_MDB_LIST)
            raw = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(raw, list):
                return {"ok": False, "libraries": [], "message": "获取飞牛媒体库列表失败"}
            libs = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                guid = _text(item.get("guid") or item.get("id"))
                paths = (
                    plugin._extract_path_candidates(item)
                    if isinstance(plugin, Fnv_refresh_v2)
                    else [str(p) for p in (item.get("dir_list") or []) if p]
                )
                libs.append(
                    {
                        "id": guid,
                        "name": _text(item.get("name") or guid),
                        "type": _text(item.get("type") or "fnv"),
                        "paths": paths,
                    }
                )
            return {"ok": True, "libraries": libs, "message": f"已获取 {len(libs)} 个飞牛影视媒体库"}

        return {"ok": False, "libraries": [], "message": f"不支持的媒体库类型：{kind}"}
    except Exception as exc:
        logger.warning("拉取远端媒体库列表失败 target=%s kind=%s: %s", getattr(target, "id", None), kind, safe_reason(exc))
        return {"ok": False, "libraries": [], "message": f"拉取远端媒体库失败：{safe_reason(exc)}"}


def _emby_notify_paths(
    url: str,
    token: str,
    paths: Sequence[str],
    prefix: Any,
    *,
    deleted_paths: Sequence[str] | None = None,
    strm_root_dir: str | None = None,
    strm_path_map: Any = None,
    meta_out: dict[str, Any] | None = None,
    target: ExternalMediaTarget | None = None,
) -> tuple[bool, list[str]]:
    """v2.50.0 (B-06/UX-12): Emby/Jellyfin 变动目录精准局部刷新（支持前缀替换防双拼、Jellyfin 404 回退及详尽诊断信息）。"""
    from app.core.net_safety import validate_outbound_url

    updates: list[dict[str, str]] = []
    mapped: list[str] = []
    created_mapped: list[str] = []
    deleted_mapped: list[str] = []
    seen_created: set[str] = set()
    for p in paths or ():
        if not _norm_path(p):
            continue
        mp = apply_strm_path_mapping(p, strm_root_dir=strm_root_dir, path_prefix=prefix, strm_path_map=strm_path_map)
        if mp and mp not in seen_created:
            seen_created.add(mp)
            mapped.append(mp)
            created_mapped.append(mp)
            updates.append({"Path": mp, "UpdateType": "Created"})
    seen_deleted: set[str] = set()
    for p in deleted_paths or ():
        if not _norm_path(p):
            continue
        mp = apply_strm_path_mapping(p, strm_root_dir=strm_root_dir, path_prefix=prefix, strm_path_map=strm_path_map)
        if mp and mp not in seen_created and mp not in seen_deleted:
            seen_deleted.add(mp)
            mapped.append(mp)
            deleted_mapped.append(mp)
            updates.append({"Path": mp, "UpdateType": "Deleted"})
    if meta_out is not None:
        meta_out["created_paths"] = created_mapped
        meta_out["deleted_paths"] = deleted_mapped
    if not updates:
        return False, []
    try:
        from app.services.media_post.emby_sync import get_cached_emby_virtual_folders

        validate_outbound_url(url)
        folders = get_cached_emby_virtual_folders(url, token)
        if target is None:
            target = ExternalMediaTarget(path_prefix=prefix, extra_config_json={"strm_path_map": strm_path_map})
        folders = selected_virtual_folders(folders, getattr(target, "library_id_or_path", None))
        check = precheck_media_refresh(target, mapped, virtual_folders=folders)
        if meta_out is not None:
            meta_out.update(status=check.status, mapping_warning=check.reason or None, folders=folders)
        if check.blocked or (deleted_mapped and check.status != "verified" and getattr(target, "library_id_or_path", None)):
            root = _norm_path(strm_root_dir) or "/strm"
            samples = [_norm_path(p).removeprefix(root + "/") for p in list(paths or deleted_paths or [])[:50]]
            rec = recommend_virtual_folder_mapping(
                strm_root=root, sample_rel_dirs=samples, locations=folder_locations(folders),
            )
            if meta_out is not None:
                meta_out["recommendation"] = safe_reason(f"{rec.reason} {rec.recommended_path_prefix or check.reason}")
            return False, mapped
        base = url.rstrip("/")
        headers = {"X-Emby-Token": token, "Content-Type": "application/json"}
        body = {"Updates": updates}
        endpoint = "/emby/Library/Media/Updated"
        resp = requests.post(
            f"{base}{endpoint}",
            headers=headers,
            json=body,
            timeout=15,
            allow_redirects=False,
        )
        # Jellyfin 部分部署不带 /emby 路径前缀，404 时自动回退 /Library/Media/Updated
        if resp.status_code == 404:
            endpoint = "/Library/Media/Updated"
            resp = requests.post(
                f"{base}{endpoint}",
                headers=headers,
                json=body,
                timeout=15,
                allow_redirects=False,
            )
        if meta_out is not None:
            meta_out["http_status"] = int(resp.status_code)
            meta_out["endpoint_used"] = endpoint
        return resp.status_code in (200, 204), mapped
    except Exception as exc:
        logger.warning("Emby/Jellyfin 局部路径刷新异常: %s", safe_reason(exc))
        if meta_out is not None:
            meta_out["error"] = safe_reason(exc, 200)
        return False, mapped


def _refresh_emby(
    plugin: Any,
    target: ExternalMediaTarget,
    paths: Sequence[str] | None,
    *,
    strm_root_dir: str | None = None,
) -> dict[str, Any]:
    raw_ids = _text(getattr(target, "library_id_or_path", ""))
    item_ids = [piece.strip() for piece in raw_ids.replace(";", ",").split(",") if piece.strip()]
    prefix = getattr(target, "path_prefix", None)
    url = _text(getattr(target, "url", ""))
    token = _text(getattr(target, "token", ""))
    eff_strm_root = _norm_path(strm_root_dir) or "/strm"

    # 1) v2.66.0 / Issue #15: 优先走 Emby 局部路径刷新（透传 strm_path_map + 校验路径映射防静默 204 + 新剧目录补发库刷新）
    if paths and isinstance(plugin, Emby) and url and token:
        from app.services.media_post.emby_sync import ensure_emby_new_work_indexed

        import inspect as _inspect

        extra = _parse_extra_config(target)
        strm_map = extra.get("strm_path_map")
        meta: dict[str, Any] = {}
        _notify_params = _inspect.signature(_emby_notify_paths).parameters
        if "strm_root_dir" in _notify_params:
            ok_path, mapped = _emby_notify_paths(
                url, token, paths, prefix, strm_root_dir=eff_strm_root, strm_path_map=strm_map,
                meta_out=meta, target=target,
            )
        else:
            ok_path, mapped = _emby_notify_paths(url, token, paths, prefix)
        mapping_warn = meta.get("mapping_warning")
        if meta.get("status") == "blocked_unmapped":
            return {
                "ok": False, "message": mapping_warn,
                "detail": {"mode": "media_updated", "status": "blocked_unmapped", "paths": mapped,
                           "mapping_warning": mapping_warn, "recommendation": meta["recommendation"]},
            }
        if ok_path:
            vfolders = meta.get("folders") or []
            new_work_res = ensure_emby_new_work_indexed(
                url, token, mapped, virtual_folders=vfolders, library_id_or_path=raw_ids, mapping_warning=mapping_warn
            )
            msg = f"已发送局部刷新请求（{len(mapped)} 个目录）"
            if new_work_res.get("triggered"):
                msg += "，已为新作品触发库扫描"
            if mapping_warn:
                logger.warning("Emby 局部刷新路径映射告警 target=%s: %s", getattr(target, "id", None), mapping_warn)
                msg = f"{msg}（路径映射告警：{mapping_warn}）"
            return {
                "ok": True,
                "message": msg,
                "detail": {
                    "mode": "media_updated", "status": meta.get("status"),
                    "paths": mapped,
                    "mapping_warning": mapping_warn,
                    "new_work_library_refresh": new_work_res,
                },
            }

    # 2) 未指定任何 item_id：真实 Emby 插件允许触发整库刷新（/emby/Library/Refresh）；单测 stub 保持缺少 id 报错语义
    if not item_ids:
        if isinstance(plugin, Emby) and url and token:
            try:
                from app.core.net_safety import validate_outbound_url

                validate_outbound_url(url)
                resp = requests.post(
                    f"{url.rstrip('/')}/emby/Library/Refresh",
                    headers={"X-Emby-Token": token},
                    timeout=15,
                    allow_redirects=False,
                )
                if resp.status_code == 404:
                    resp = requests.post(
                        f"{url.rstrip('/')}/Library/Refresh",
                        headers={"X-Emby-Token": token},
                        timeout=15,
                        allow_redirects=False,
                    )
                ok_full = resp.status_code in (200, 204)
                return {
                    "ok": ok_full,
                    "message": "整库刷新成功" if ok_full else f"整库刷新失败（HTTP {resp.status_code}）",
                    "detail": {"mode": "full_library"},
                }
            except Exception as exc:
                return {"ok": False, "message": f"整库刷新异常：{safe_reason(exc)}", "detail": {"error": safe_reason(exc)}}
        return {"ok": False, "message": "Emby 目标缺少 library_id_or_path（需要媒体库或条目的 item id）", "detail": None}

    if paths:
        logger.info("Emby 目标同时按 item id 刷新：%s（paths=%s）", safe_reason(item_ids), safe_reason(list(paths)))

    results: list[dict[str, Any]] = []
    any_ok = False
    for eid in item_ids:
        ok_one = bool(plugin.refresh(eid))
        any_ok = any_ok or ok_one
        results.append({"emby_id": eid, "ok": ok_one})
    failed_ids = [r["emby_id"] for r in results if not r["ok"]]
    ok_all = any_ok and not failed_ids
    msg = (
        "刷新成功"
        if ok_all
        else (f"部分库刷新失败：{','.join(failed_ids)}" if any_ok else "刷新失败（Emby 返回异常或 item id 不存在）")
    )
    return {
        "ok": ok_all,
        "message": msg,
        "detail": {
            "emby_id": item_ids[0] if len(item_ids) == 1 else item_ids,
            "results": results,
            "ignored_paths": list(paths or []),
        },
    }


def _refresh_plex(
    plugin: Any, target: ExternalMediaTarget, paths: Sequence[str] | None, *, strm_root_dir: str | None = None,
) -> dict[str, Any]:
    from app.services._parts_b7_fix1.post import LocalRefreshPaths

    prefix = getattr(target, "path_prefix", None)
    extra = _parse_extra_config(target)
    strm_map = extra.get("strm_path_map")
    eff_root = _norm_path(strm_root_dir) or "/strm"
    candidates: list[str] = [p for p in (paths or []) if _norm_path(p)]
    if not candidates:
        fallback = _text(getattr(target, "library_id_or_path", ""))
        if fallback:
            candidates = [fallback]
    if not candidates:
        return {"ok": False, "message": "Plex 目标缺少媒体库路径", "detail": None}
    results: list[dict[str, Any]] = []
    for raw in candidates:
        server_path = apply_strm_path_mapping(raw, strm_root_dir=eff_root, path_prefix=prefix, strm_path_map=strm_map)
        try:
            ok = bool(plugin.refresh(server_path))
            error = ""
        except Exception as exc:
            ok, error = False, safe_reason(exc)
        results.append({"local_path": _text(raw), "server_path": server_path, "ok": ok, "error": error})
    if isinstance(paths, LocalRefreshPaths):
        paths.classify_plex(plugin, results)
    return _plex_outcome(results, prefix)


def _plex_outcome(results, prefix):
    any_ok = any(row["ok"] for row in results)
    failed_paths = [row["server_path"] for row in results if not row["ok"] and not row.get("skipped")]
    message = "刷新成功" if any_ok and not failed_paths else (
        "部分路径刷新失败：" + ", ".join(failed_paths) if any_ok else "刷新失败（路径不在 Plex 媒体库范围内）"
    )
    return {"ok": any_ok and not failed_paths, "message": message, "detail": {"paths": results, "path_prefix": prefix}}


def _refresh_fnv(
    plugin: Any,
    target: ExternalMediaTarget,
    paths: Sequence[str] | None,
    *,
    strm_root_dir: str | None = None,
) -> dict[str, Any]:
    raw_libs = _text(getattr(target, "library_id_or_path", ""))
    prefix = getattr(target, "path_prefix", None)
    extra = _parse_extra_config(target)
    strm_map = extra.get("strm_path_map")
    eff_root = _norm_path(strm_root_dir) or "/strm"
    dir_list = [
        apply_strm_path_mapping(p, strm_root_dir=eff_root, path_prefix=prefix, strm_path_map=strm_map)
        for p in (paths or [])
        if _norm_path(p)
    ]

    if isinstance(plugin, Fnv_refresh_v2):
        lib_ids = [piece.strip() for piece in raw_libs.replace(";", ",").split(",") if piece.strip()]
        if not lib_ids:
            # 未显式填 guid 时按路径自动匹配飞牛媒体库
            probe_path = dir_list[0] if dir_list else _norm_path(prefix or "/")
            lib_ids = plugin._get_matching_library_ids(probe_path) if probe_path else []
        if not lib_ids:
            return {"ok": False, "message": "飞牛影视未匹配到目标媒体库（请填写 guid 或配置正确路径前缀）", "detail": None}
        scanned_any = False
        per_lib: list[dict[str, Any]] = []
        for lib_id in lib_ids:
            if dir_list:
                ok_lib = all(plugin._scan_library(lib_id, d) for d in dir_list)
            else:
                payload = plugin._request("POST", f"{Fnv_refresh_v2.API_PREFIX}/mdb/scan/{lib_id}", data={})
                ok_lib = bool(payload and payload.get("code") == 0)
            scanned_any = scanned_any or ok_lib
            per_lib.append({"library_id": lib_id, "ok": ok_lib})
        if scanned_any and getattr(plugin, "remove_useless_wait", -1) >= 0:
            try:
                plugin._remove_useless()
            except Exception as _exc:
                logger.warning("handled exception at services/media_post/refresh.py:436: %s", safe_reason(_exc))
        return {
            "ok": scanned_any,
            "message": "刷新成功" if scanned_any else "刷新失败（飞牛影视 v2 接口返回异常）",
            "detail": {"protocol": "fnv_v2", "libraries": per_lib, "dir_list": dir_list},
        }

    library_id = raw_libs
    if not library_id:
        return {"ok": False, "message": "飞牛影视目标缺少 library_id_or_path（需要媒体库 guid）", "detail": None}
    ok = bool(plugin._refresh_library(library_id, dir_list=dir_list or None))
    return {
        "ok": ok,
        "message": "刷新成功" if ok else "刷新失败（飞牛影视返回异常，通常是缺签名配置或 token 失效）",
        "detail": {"library_id": library_id, "dir_list": dir_list},
    }


def refresh_target_plugin(
    target: ExternalMediaTarget,
    paths: Sequence[str] | None = None,
    *,
    strm_root_dir: str | None = None,
) -> dict[str, Any]:
    """真调插件刷新一次，返回 `{ok, message, detail}`。不落库。"""
    kind = _text(getattr(target, "kind", "")).lower()
    try:
        plugin = build_plugin(target)
    except MediaTargetConfigError as exc:
        return {"ok": False, "message": safe_reason(exc), "detail": None}
    except Exception as exc:
        logger.warning("外部媒体库目标构造异常 target=%s: %s", getattr(target, "id", None), safe_reason(exc))
        return {"ok": False, "message": f"插件初始化异常：{safe_reason(exc)}", "detail": {"error": safe_reason(exc)}}

    try:
        if kind == "emby":
            return _refresh_emby(plugin, target, paths, strm_root_dir=strm_root_dir)
        if kind == "plex":
            return _refresh_plex(plugin, target, paths, strm_root_dir=strm_root_dir)
        if kind == "fnv":
            return _refresh_fnv(plugin, target, paths, strm_root_dir=strm_root_dir)
        return {"ok": False, "message": f"不支持的媒体库类型：{kind}", "detail": None}
    except Exception as exc:
        logger.warning("刷新外部媒体库异常 target=%s kind=%s: %s", getattr(target, "id", None), kind, safe_reason(exc))
        return {"ok": False, "message": f"刷新异常：{safe_reason(exc)}", "detail": {"error": safe_reason(exc)}}


# ---------------------------------------------------------------- 落库封装


def _safe_log_detail(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _safe_log_detail(v) for key, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_log_detail(v) for v in value]
    return safe_reason(value, 4096) if isinstance(value, str) else value


def write_refresh_log(
    db: Session,
    target: ExternalMediaTarget,
    *,
    trigger: str = _TRIGGER_MANUAL,
    success: bool,
    message: str | None,
    detail: Any = None,
) -> MediaRefreshLog:
    """写一行刷新/测试留痕（调用方负责 commit）。"""
    row = MediaRefreshLog(
        target_id=int(target.id),
        kind=_text(getattr(target, "kind", "")),
        trigger=trigger if trigger in (_TRIGGER_MANUAL, _TRIGGER_POST_PROCESS) else _TRIGGER_MANUAL,
        success=bool(success) and not (isinstance(detail, dict) and detail.get("status") in {
            "unverified", "warn", "blocked_unmapped",
        }),
        message=safe_reason(message, 2000) if message else None,
        detail_json=_dump(_safe_log_detail(detail)),
    )
    db.add(row)
    db.flush()
    return row


def test_target(
    db: Session,
    target: ExternalMediaTarget,
    *,
    trigger: str = _TRIGGER_MANUAL,
    log: list[str] | None = None,
) -> dict[str, Any]:
    """测试连接：真探测 + 写 MediaRefreshLog + 更新 last_test_*。"""
    outcome = probe_target(target, strm_root_dir=_resolve_effective_strm_root_dir(db))
    target.last_test_at = _now()
    target.last_test_ok = bool(outcome["ok"])
    target.last_error = None if outcome["ok"] else _text(outcome.get("message"))[:2000]
    write_refresh_log(
        db,
        target,
        trigger=trigger,
        success=bool(outcome["ok"]),
        message=_text(outcome.get("message"))[:2000] or None,
        detail=outcome.get("detail"),
    )
    _log_line(log, f"测试媒体库目标 {getattr(target, 'name', '')}: {'成功' if outcome['ok'] else '失败'}")
    return {"ok": bool(outcome["ok"]), "message": outcome.get("message"), "detail": outcome.get("detail")}


def _resolve_effective_strm_root_dir(db: Session, override: str | None = None) -> str:
    if _norm_path(override):
        return _norm_path(override)
    try:
        from app.services.media_post.strm import load_strm_config_snapshot

        cfg = load_strm_config_snapshot(db)
        return _norm_path(cfg.get("strm_root_dir")) or "/strm"
    except Exception as exc:
        logger.debug("resolve_effective_strm_root_dir fallback /strm: %s", safe_reason(exc))
        return "/strm"


def _refresh_read_scope(db: Session):
    # Never commit or roll back a caller-owned transaction (including an in-memory SQLite binding).
    return nullcontext(db) if db.in_transaction() else session_from_db(db, auto_commit=False)


def _refresh_batch_inputs(
    db: Session, root: str | None, *, resolve_root: bool,
    skip_media_kinds: frozenset[str] = frozenset(),
) -> tuple[list[ExternalMediaTarget], str | None]:
    """Read snapshots without loading refresh history or holding a connection across the batch."""
    with _refresh_read_scope(db) as read:
        stmt = select(ExternalMediaTarget).options(raiseload("*")).where(ExternalMediaTarget.enabled.is_(True))
        if skip_media_kinds:
            stmt = stmt.where(ExternalMediaTarget.kind.not_in(skip_media_kinds))
        targets = list(read.scalars(stmt.order_by(ExternalMediaTarget.id)))
        return targets, _resolve_effective_strm_root_dir(read, root) if resolve_root else root


def _persist_outcome(db: Session, target: ExternalMediaTarget, trigger: str, outcome: dict[str, Any]) -> None:
    detail = outcome.get("detail")
    message = _text(outcome.get("message"))[:2000]
    warning = detail.get("mapping_warning") if isinstance(detail, dict) else None
    if warning or not outcome["ok"]:
        row = db.get(ExternalMediaTarget, target.id, options=[raiseload("*")])
        if row is not None:
            row.last_error = safe_reason(warning or message or "刷新失败", 2000)
    write_refresh_log(db, target, trigger=trigger, success=outcome["ok"], message=message or None, detail=detail)


def refresh_target(
    db: Session,
    target: ExternalMediaTarget,
    *,
    paths: Sequence[str] | None = None,
    trigger: str = _TRIGGER_MANUAL,
    log: list[str] | None = None,
    strm_root_dir: str | None = None,
) -> dict[str, Any]:
    """刷新一个目标：真调插件 + 写 MediaRefreshLog + 失败时更新 last_error。"""
    with _refresh_read_scope(db) as read:
        eff_root = _resolve_effective_strm_root_dir(read, strm_root_dir) if paths else strm_root_dir
        identity = inspect(target).identity
        if identity and inspect(target).expired:
            target = read.get(ExternalMediaTarget, identity, options=[raiseload("*")])
    outcome = refresh_target_plugin(target, paths, strm_root_dir=eff_root)
    ok = bool(outcome["ok"])
    message = _text(outcome.get("message"))[:2000]
    _persist_outcome(db, target, trigger, outcome)
    _log_line(
        log,
        f"刷新媒体库 {getattr(target, 'name', '')}({getattr(target, 'kind', '')}): {'成功' if ok else '失败 ' + message}",
    )
    return {"ok": ok, "message": outcome.get("message"), "detail": outcome.get("detail")}


def _dead_item_manifest_count(db, root):
    """A live manifest member proves the mount contains more than bookkeeping files."""
    from pathlib import Path
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts import manifest_store as store
    from app.services.dl302_strm_parts.shared_write import output_path
    from app.db.session import session_from_db

    if not root:
        return 0
    try:
        with session_from_db(db, auto_commit=False) as read:
            cfg = strm.load_effective_strm_config(read, create_if_missing=False)
            if not cfg.get("strm_enabled") or not cfg.get("strm_prefix_url"):
                return 0
            base, configured = Path(root).absolute(), Path(cfg.get("strm_root_dir") or "/strm").absolute()
            if base != configured or ".." in base.parts:
                return 0
            if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (base, *base.parents)):
                return 0
            if not base.is_dir() or not any(base.iterdir()):
                return 0
            if not any(strm.list_account_strm_sources(cfg, acc) for acc in strm.list_strm_source_accounts(read)):
                return 0
            if strm._inspect_reconcile_unsafe_accounts(read, cfg):
                return 0
            mode = strm._normalize_strm_mode(cfg.get("strm_mode") or "auto")
            if store.is_legacy_manifest_pending_migration(base, mode):
                valid, paths = store.load_effective_manifest_rel_paths(base, mode, db=read)
                count = len(paths) if valid else 0
            else:
                paths = store.iter_db_manifest_rel_paths(read, root_dir=base, mode=mode, limit=32)
                count = store.count_db_manifest_entries(read, root_dir=base, mode=mode)
            for rel in paths:
                path = output_path(base, rel)
                if path and path.suffix.lower() == ".strm" and path.is_file():
                    return count
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("Emby STRM root unverifiable: %s", safe_reason(exc))
    return 0


def _can_remove_dead_items(db, root):
    return _dead_item_manifest_count(db, root) > 0


def refresh_dirty_dirs_enabled(
    db: Session,
    *,
    skip_media_kinds: frozenset[str] = frozenset(),
    paths: Sequence[str],
    deleted_paths: Sequence[str] | None = None,
    deleted_strm_paths: Sequence[str] | None = None,
    trigger: str = _TRIGGER_POST_PROCESS,
    log: list[str] | None = None,
    strm_root_dir: str | None = None,
    source_trigger: str = "",
    sync_safe: bool = False,
) -> dict[str, Any]:
    """v2.50.0 / Issue #15: PB 级 STRM 变动局部刷新（路径映射校验、全新作品补发库扫描、三端删除联动 DELETE /emby/Items/{id}）。"""
    clean_created = [p for p in (paths or ()) if _norm_path(p)]
    clean_deleted = [p for p in (deleted_paths or ()) if _norm_path(p)]
    clean_deleted_strms = [p for p in (deleted_strm_paths or ()) if _norm_path(p)]
    if not clean_created and not clean_deleted and not clean_deleted_strms:
        return {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": [], "message": "no_dirty_dirs"}

    summary: dict[str, Any] = {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": []}
    try:
        targets, eff_root = _refresh_batch_inputs(db, strm_root_dir, resolve_root=True, skip_media_kinds=skip_media_kinds)
    except Exception as exc:
        logger.warning("查询外部媒体库目标失败：%s", safe_reason(exc))
        return {**summary, "ok": False, "message": safe_reason(exc)}

    summary["total"] = len(targets)
    if not targets:
        return {**summary, "ok": True, "message": "no_enabled_target"}

    pending = []
    all_dirs = list(dict.fromkeys(clean_created + clean_deleted))
    strm_root_dir = eff_root
    for target in targets:
        kind = _text(getattr(target, "kind", "")).lower()
        if kind == "emby":
            strm_map = _parse_extra_config(target).get("strm_path_map")
            from app.services.media_post.emby_sync import (
                delete_emby_items_for_strm_paths, delete_emby_dead_items_for_dirs,
                ensure_emby_new_work_indexed,
            )

            url = _text(getattr(target, "url", ""))
            token = _text(getattr(target, "token", ""))
            prefix = getattr(target, "path_prefix", None)
            meta_box: dict[str, Any] = {}
            emby_del_res: dict[str, Any] = {}
            new_work_res: dict[str, Any] = {}
            mapping_warn: str | None = None
            if not url or not token:
                ok_one, mapped, msg_one = False, [], "Emby/Jellyfin 目标缺少 url 或 token"
            else:
                if clean_deleted_strms:
                    emby_del_res = delete_emby_items_for_strm_paths(
                        url, token, clean_deleted_strms,
                        strm_root_dir=strm_root_dir, path_prefix=prefix, strm_path_map=strm_map,
                        apply_mapping_fn=apply_strm_path_mapping, library_id_or_path=target.library_id_or_path,
                    )
                if clean_created or clean_deleted:
                    ok_one, mapped = _emby_notify_paths(
                        url, token, clean_created, prefix,
                        deleted_paths=clean_deleted, strm_root_dir=strm_root_dir, strm_path_map=strm_map, meta_out=meta_box, target=target,
                    )
                else:
                    ok_one, mapped = bool(emby_del_res.get("deleted_count") or not emby_del_res.get("errors")), list(emby_del_res.get("matched_paths") or [])
                mapping_warn = meta_box.get("mapping_warning")
                if sync_safe and clean_deleted and ok_one and meta_box.get("status") == "verified" and not emby_del_res.get("errors"):
                    dead = delete_emby_dead_items_for_dirs(url, token, clean_deleted, strm_root_dir=strm_root_dir,
                        path_prefix=prefix, strm_path_map=strm_map, sync_safe=True,
                        library_id_or_path=target.library_id_or_path,
                        verify=lambda: _dead_item_manifest_count(db, strm_root_dir))
                    emby_del_res["deleted_count"] = int(emby_del_res.get("deleted_count") or 0) + dead["deleted_count"]
                    emby_del_res.setdefault("deleted_ids", []).extend(dead["deleted_ids"])
                    if dead["errors"]:
                        ok_one = False
                vfolders = meta_box.get("folders") or []
                if ok_one and meta_box.get("created_paths"):
                    new_work_res = ensure_emby_new_work_indexed(
                        url, token, meta_box.get("created_paths") or [],
                        virtual_folders=vfolders, library_id_or_path=_text(getattr(target, "library_id_or_path", "")),
                        mapping_warning=mapping_warn,
                    )
                status_hint = f" HTTP {meta_box['http_status']}" if meta_box.get("http_status") else ""
                del_cnt = int(emby_del_res.get("deleted_count") or 0)
                extra_notes = [
                    *([] if del_cnt <= 0 else [f"直删 Emby 条目 {del_cnt} 项"]),
                    *([] if not new_work_res.get("triggered") else ["新作品已补发库扫描"]),
                    *([] if not mapping_warn else [f"路径映射告警：{mapping_warn}"]),
                ]
                note_suffix = f"（{'；'.join(extra_notes)}）" if extra_notes else ""
                msg_one = (
                    f"已发送 STRM 变动目录局部刷新请求（{len(mapped)} 个目录{status_hint}）{note_suffix}"
                    if ok_one
                    else f"STRM 变动目录局部刷新失败（{len(mapped)} 个目录{status_hint}）{note_suffix}"
                )
            if mapping_warn:
                logger.warning("Emby 局部刷新路径映射告警 target=%s: %s", target.id, mapping_warn)
            outcome = {
                "ok": ok_one, "message": msg_one, "detail": {
                    "status": meta_box.get("status"), "recommendation": meta_box.get("recommendation"),
                    "mode": "strm_dirty_dirs", "source_trigger": source_trigger or trigger,
                    "strm_root_dir": strm_root_dir, "paths": mapped,
                    "created_paths": meta_box.get("created_paths") or [],
                    "deleted_paths": meta_box.get("deleted_paths") or [],
                    "deleted_count": len(clean_deleted),
                    "emby_deleted_items": int(emby_del_res.get("deleted_count") or 0),
                    "emby_deleted_ids": list(emby_del_res.get("deleted_ids") or []),
                    "emby_delete_permission_denied": bool(emby_del_res.get("permission_denied")),
                    "mapping_warning": mapping_warn,
                    "new_work_library_refresh": new_work_res or None,
                    "http_status": meta_box.get("http_status"), "endpoint_used": meta_box.get("endpoint_used"),
                    "error": meta_box.get("error"),
                },
            }
            _log_line(log, f"局部刷新媒体库 {getattr(target, 'name', '')}(emby): {msg_one}")
            res_entry = {
                "target_id": int(target.id), "name": target.name, "kind": kind, "ok": ok_one,
                "status": meta_box.get("status"), "message": msg_one, "paths": mapped, "mapping_warning": mapping_warn,
                "emby_deleted_items": int(emby_del_res.get("deleted_count") or 0),
            }
        else:
            outcome = refresh_target_plugin(target, paths=all_dirs, strm_root_dir=eff_root)
            ok_one = bool(outcome.get("ok"))
            res_entry = {"target_id": int(target.id), "name": target.name, "kind": kind, "ok": ok_one, "message": outcome.get("message")}
        pending.append((target, outcome))
        if ok_one:
            summary["success"] += 1
        else:
            summary["failed"] += 1
        summary["targets"].append(res_entry)

    for target, outcome in pending:
        _persist_outcome(db, target, trigger, outcome)
    summary["ok"] = summary["failed"] == 0
    return summary


def refresh_all_enabled(
    db: Session,
    *,
    skip_media_kinds: frozenset[str] = frozenset(),
    paths: Sequence[str] | None = None,
    trigger: str = _TRIGGER_POST_PROCESS,
    log: list[str] | None = None,
    strm_root_dir: str | None = None,
) -> dict[str, Any]:
    """刷新所有 enabled=True 的目标（整理后处理链用）。

    单个目标失败不影响其它目标；返回 `{ok, total, success, failed, targets}`。
    """
    summary: dict[str, Any] = {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": []}
    try:
        targets, eff_root = _refresh_batch_inputs(db, strm_root_dir, resolve_root=bool(paths), skip_media_kinds=skip_media_kinds)
    except Exception as exc:
        logger.warning("查询外部媒体库目标失败：%s", safe_reason(exc))
        _log_line(log, f"刷新媒体库跳过：查询目标失败 {safe_reason(exc)}")
        return {**summary, "ok": False, "message": safe_reason(exc)}

    summary["total"] = len(targets)
    if not targets:
        _log_line(log, "刷新媒体库跳过：没有启用的目标")
        summary["ok"] = False
        summary["message"] = "no_enabled_target"
        return summary

    pending = []
    for target in targets:
        try:
            outcome = refresh_target_plugin(target, paths, strm_root_dir=eff_root)
        except Exception as exc:
            logger.warning("刷新目标失败 target=%s: %s", target.id, safe_reason(exc))
            outcome = {"ok": False, "message": f"异常：{safe_reason(exc)}", "detail": {"error": safe_reason(exc)}}
        pending.append((target, outcome))
        _log_line(log, f"刷新媒体库 {target.name}({target.kind}) {outcome.get('message')}")
        summary["targets"].append({
            "id": target.id, "name": target.name, "kind": target.kind, "ok": bool(outcome["ok"]),
            "message": outcome.get("message"), "paths": (outcome.get("detail") or {}).get("paths", []),
        })
        if outcome["ok"]:
            summary["success"] += 1
        else:
            summary["failed"] += 1

    for target, outcome in pending:
        _persist_outcome(db, target, trigger, outcome)
    db.flush()
    summary["ok"] = summary["failed"] == 0
    if summary["failed"]:
        _log_line(log, f"刷新媒体库：成功 {summary['success']} / 失败 {summary['failed']}")
    return summary


def recent_logs(db: Session, target_id: int, *, limit: int = _DEFAULT_LOG_LIMIT) -> list[MediaRefreshLog]:
    """取某个目标最近的刷新留痕。"""
    safe_limit = max(1, min(int(limit or _DEFAULT_LOG_LIMIT), 500))
    return list(
        db.execute(
            select(MediaRefreshLog)
            .where(MediaRefreshLog.target_id == int(target_id))
            .order_by(MediaRefreshLog.id.desc())
            .limit(safe_limit)
        )
        .scalars()
        .all()
    )


def purge_logs(db: Session, target_id: int, *, keep: int = _DEFAULT_LOG_LIMIT) -> int:
    """只保留最近 `keep` 条留痕，返回删除条数（防止后处理链把日志表撑爆）。"""
    rows = list(
        db.execute(
            select(MediaRefreshLog.id)
            .where(MediaRefreshLog.target_id == int(target_id))
            .order_by(MediaRefreshLog.id.desc())
            .offset(max(1, int(keep)))
        )
        .scalars()
        .all()
    )
    if not rows:
        return 0
    db.execute(MediaRefreshLog.__table__.delete().where(MediaRefreshLog.id.in_(rows)))
    return len(rows)


def purge_all_logs(db: Session, *, keep: int = _DEFAULT_LOG_LIMIT) -> int:
    """清理全部外部媒体库目标的旧刷新日志，每个目标仅保留最近 keep 条。"""
    target_ids = list(db.execute(select(ExternalMediaTarget.id)).scalars().all())
    deleted = 0
    for tid in target_ids:
        deleted += purge_logs(db, int(tid), keep=keep)
    return deleted


def iter_enabled_targets(db: Session) -> Iterable[ExternalMediaTarget]:
    """枚举启用的目标（pipeline 里做统计用）。"""
    return db.execute(
        select(ExternalMediaTarget)
        .where(ExternalMediaTarget.enabled.is_(True))
        .order_by(ExternalMediaTarget.id.asc())
    ).scalars()


__all__ = [
    "MediaTargetConfigError",
    "parse_strm_path_map",
    "apply_strm_path_mapping",
    "_apply_prefix",
    "_norm_path",
    "build_plugin",
    "iter_enabled_targets",
    "list_remote_libraries",
    "probe_target",
    "purge_all_logs",
    "purge_logs",
    "recent_logs",
    "refresh_all_enabled",
    "refresh_target",
    "refresh_target_plugin",
    "test_target",
    "write_refresh_log",
]
