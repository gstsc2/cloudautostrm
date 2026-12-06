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

import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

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


def _norm_path(value: Any) -> str:
    return _text(value).replace("\\", "/").rstrip("/")


def _apply_prefix(path: str, prefix: Any) -> str:
    """把本地/网盘路径映射成媒体服务器视角的路径（prefix 为空则原样返回）。"""
    cleaned = _norm_path(path)
    head = _norm_path(prefix)
    if not head:
        return cleaned
    if not cleaned:
        return head
    if cleaned == head or cleaned.startswith(head + "/"):
        return cleaned
    return f"{head}/{cleaned.lstrip('/')}"


def parse_strm_path_map(raw_map: Any) -> list[tuple[str, str]]:
    """v2.50.0 (B-06): 解析显式 STRM 路径替换映射（支持多行 `/strm => /vol3/strm`、dict 或 list[dict]），按源前缀长度降序。"""
    pairs: list[tuple[str, str]] = []
    if not raw_map:
        return pairs
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            src = _norm_path(k)
            dst = _norm_path(v)
            if src and dst:
                pairs.append((src, dst))
    elif isinstance(raw_map, list):
        for item in raw_map:
            if isinstance(item, dict):
                src = _norm_path(item.get("from") or item.get("src") or item.get("source"))
                dst = _norm_path(item.get("to") or item.get("dst") or item.get("target"))
                if src and dst:
                    pairs.append((src, dst))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                src = _norm_path(item[0])
                dst = _norm_path(item[1])
                if src and dst:
                    pairs.append((src, dst))
    elif isinstance(raw_map, str):
        for line in raw_map.splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            sep = "=>" if "=>" in text else ("->" if "->" in text else (":" if text.count(":") == 1 else ""))
            if not sep:
                continue
            left, right = text.split(sep, 1)
            src = _norm_path(left)
            dst = _norm_path(right)
            if src and dst:
                pairs.append((src, dst))
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def apply_strm_path_mapping(
    path: str,
    *,
    strm_root_dir: str | None = None,
    path_prefix: Any = None,
    strm_path_map: Any = None,
) -> str:
    """v2.50.0 (B-06): 将容器内 STRM 路径精确映射为媒体服务器视角路径（优先显式替换，次之替换 strm_root_dir，杜绝 /vol1/strm/strm/... 双拼）。"""
    cleaned = _norm_path(path)
    if not cleaned:
        return ""
    for src, dst in parse_strm_path_map(strm_path_map):
        if cleaned == src:
            return dst
        if cleaned.startswith(src + "/"):
            return f"{dst}{cleaned[len(src):]}"
    head = _norm_path(path_prefix)
    root = _norm_path(strm_root_dir)
    if head and root and root != "/":
        if cleaned == root:
            return head
        if cleaned.startswith(root + "/"):
            return f"{head}{cleaned[len(root):]}"
    return _apply_prefix(cleaned, head)


def _dump(detail: Any) -> str | None:
    if detail is None:
        return None
    try:
        return json.dumps(detail, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - 理论上不会发生
        return str(detail)


def _log_line(log: list[str] | None, message: str) -> None:
    if log is not None:
        log.append(message)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- 插件构造


def _parse_extra_config(target: ExternalMediaTarget) -> dict[str, Any]:
    raw = getattr(target, "extra_config_json", None)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError) as _exc:
        logger.debug("handled exception at services/media_post/refresh.py:99: %s", _exc)
        return {}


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
        raise MediaTargetConfigError(str(exc)) from exc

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
            logger.warning("Plex 取媒体库列表失败 target=%s: %s", getattr(target, "id", None), exc)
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


def probe_target(target: ExternalMediaTarget) -> dict[str, Any]:
    """测试连接：返回 `{ok, message, detail}`。异常/失败都翻译成 ok=False。"""
    try:
        plugin = build_plugin(target)
    except MediaTargetConfigError as exc:
        return {"ok": False, "message": str(exc), "detail": None}
    except Exception as exc:  # 插件构造里也可能抛（网络库/参数错误）
        logger.warning("外部媒体库目标构造异常 target=%s: %s", getattr(target, "id", None), exc, exc_info=True)
        return {"ok": False, "message": f"插件初始化异常：{exc}", "detail": {"error": repr(exc)}}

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
                    sample_mapped = apply_strm_path_mapping(
                        "/strm/DemoAccount/Movies",
                        strm_root_dir="/strm",
                        path_prefix=getattr(target, "path_prefix", None),
                        strm_path_map=extra.get("strm_path_map"),
                    )
                    detail["sample_mapped_path"] = sample_mapped
                    if locs and not any(
                        sample_mapped == loc or sample_mapped.startswith(loc + "/") or loc.startswith(sample_mapped + "/")
                        for loc in locs
                    ):
                        detail["mapping_warning"] = (
                            f"样本映射路径 {sample_mapped} 未匹配到媒体库目录（{', '.join(locs[:4])}），"
                            "请核对「STRM 路径替换映射」或「路径前缀」，避免 Emby 返回 204 却未实际扫描"
                        )
            except Exception as probe_lib_exc:
                logger.debug("probe_target virtual folders check skipped: %s", probe_lib_exc)
        return {"ok": ok, "message": message, "detail": detail}
    except Exception as exc:
        logger.warning("外部媒体库连接测试异常 target=%s: %s", getattr(target, "id", None), exc, exc_info=True)
        return {"ok": False, "message": f"连接测试异常：{exc}", "detail": {"error": repr(exc)}}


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
        logger.warning("拉取远端媒体库列表失败 target=%s kind=%s: %s", getattr(target, "id", None), kind, exc)
        return {"ok": False, "libraries": [], "message": f"拉取远端媒体库失败：{exc}"}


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
        validate_outbound_url(url)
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
        logger.warning("Emby/Jellyfin 局部路径刷新异常 url=%s: %s", url, exc)
        if meta_out is not None:
            meta_out["error"] = str(exc)[:200]
        return False, mapped


def _refresh_emby(plugin: Any, target: ExternalMediaTarget, paths: Sequence[str] | None) -> dict[str, Any]:
    raw_ids = _text(getattr(target, "library_id_or_path", ""))
    item_ids = [piece.strip() for piece in raw_ids.replace(";", ",").split(",") if piece.strip()]
    prefix = getattr(target, "path_prefix", None)
    url = _text(getattr(target, "url", ""))
    token = _text(getattr(target, "token", ""))

    # 1) 如果传了 paths 且用的是真实 Emby 插件（并配了 path_prefix 或未指定 item_ids），先走 Emby 官方局部路径刷新 API
    if paths and isinstance(plugin, Emby) and (prefix or not item_ids):
        ok_path, mapped = _emby_notify_paths(url, token, paths, prefix)
        if ok_path and not item_ids:
            return {
                "ok": True,
                "message": f"局部路径刷新成功（{len(mapped)} 个目录）",
                "detail": {"mode": "media_updated", "paths": mapped},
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
                return {"ok": False, "message": f"整库刷新异常：{exc}", "detail": {"error": repr(exc)}}
        return {"ok": False, "message": "Emby 目标缺少 library_id_or_path（需要媒体库或条目的 item id）", "detail": None}

    if paths:
        logger.info("Emby 目标同时按 item id 刷新：%s（paths=%s）", item_ids, list(paths))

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
        "ok": any_ok,
        "message": msg,
        "detail": {
            "emby_id": item_ids[0] if len(item_ids) == 1 else item_ids,
            "results": results,
            "ignored_paths": list(paths or []),
        },
    }


def _refresh_plex(plugin: Any, target: ExternalMediaTarget, paths: Sequence[str] | None) -> dict[str, Any]:
    prefix = getattr(target, "path_prefix", None)
    candidates: list[str] = [p for p in (paths or []) if _norm_path(p)]
    if not candidates:
        fallback = _text(getattr(target, "library_id_or_path", ""))
        if fallback:
            candidates = [fallback]
    if not candidates:
        return {
            "ok": False,
            "message": "Plex 目标缺少 library_id_or_path（或请求里没带 paths），没有可刷新的目录",
            "detail": None,
        }
    results: list[dict[str, Any]] = []
    any_ok = False
    for raw in candidates:
        server_path = _apply_prefix(raw, prefix)
        ok = bool(plugin.refresh(server_path))
        any_ok = any_ok or ok
        results.append({"local_path": _text(raw), "server_path": server_path, "ok": ok})
    failed_paths = [row["server_path"] for row in results if not row["ok"]]
    message = "刷新成功" if any_ok and not failed_paths else (
        "部分路径刷新失败：" + ", ".join(failed_paths) if any_ok else "刷新失败（路径不在 Plex 媒体库范围内）"
    )
    return {"ok": any_ok, "message": message, "detail": {"paths": results, "path_prefix": prefix}}


def _refresh_fnv(plugin: Any, target: ExternalMediaTarget, paths: Sequence[str] | None) -> dict[str, Any]:
    raw_libs = _text(getattr(target, "library_id_or_path", ""))
    prefix = getattr(target, "path_prefix", None)
    dir_list = [_apply_prefix(p, prefix) for p in (paths or []) if _norm_path(p)]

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
                logger.warning("handled exception at services/media_post/refresh.py:436: %s", _exc)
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
    target: ExternalMediaTarget, paths: Sequence[str] | None = None
) -> dict[str, Any]:
    """真调插件刷新一次，返回 `{ok, message, detail}`。不落库。"""
    kind = _text(getattr(target, "kind", "")).lower()
    try:
        plugin = build_plugin(target)
    except MediaTargetConfigError as exc:
        return {"ok": False, "message": str(exc), "detail": None}
    except Exception as exc:
        logger.warning("外部媒体库目标构造异常 target=%s: %s", getattr(target, "id", None), exc, exc_info=True)
        return {"ok": False, "message": f"插件初始化异常：{exc}", "detail": {"error": repr(exc)}}

    try:
        if kind == "emby":
            return _refresh_emby(plugin, target, paths)
        if kind == "plex":
            return _refresh_plex(plugin, target, paths)
        if kind == "fnv":
            return _refresh_fnv(plugin, target, paths)
        return {"ok": False, "message": f"不支持的媒体库类型：{kind}", "detail": None}
    except Exception as exc:
        logger.warning("刷新外部媒体库异常 target=%s kind=%s: %s", getattr(target, "id", None), kind, exc, exc_info=True)
        return {"ok": False, "message": f"刷新异常：{exc}", "detail": {"error": repr(exc)}}


# ---------------------------------------------------------------- 落库封装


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
        success=bool(success),
        message=message,
        detail_json=_dump(detail),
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
    outcome = probe_target(target)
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


def refresh_target(
    db: Session,
    target: ExternalMediaTarget,
    *,
    paths: Sequence[str] | None = None,
    trigger: str = _TRIGGER_MANUAL,
    log: list[str] | None = None,
) -> dict[str, Any]:
    """刷新一个目标：真调插件 + 写 MediaRefreshLog + 失败时更新 last_error。"""
    outcome = refresh_target_plugin(target, paths)
    ok = bool(outcome["ok"])
    message = _text(outcome.get("message"))[:2000]
    if not ok:
        target.last_error = message or "刷新失败"
    write_refresh_log(
        db,
        target,
        trigger=trigger,
        success=ok,
        message=message or None,
        detail=outcome.get("detail"),
    )
    _log_line(
        log,
        f"刷新媒体库 {getattr(target, 'name', '')}({getattr(target, 'kind', '')}): {'成功' if ok else '失败 ' + message}",
    )
    return {"ok": ok, "message": outcome.get("message"), "detail": outcome.get("detail")}


def refresh_dirty_dirs_enabled(
    db: Session,
    *,
    paths: Sequence[str],
    deleted_paths: Sequence[str] | None = None,
    trigger: str = _TRIGGER_POST_PROCESS,
    log: list[str] | None = None,
    strm_root_dir: str | None = None,
    source_trigger: str = "",
) -> dict[str, Any]:
    """v2.50.0 (B-06/UX-12): 面向 PB 级 STRM 同步的精准变动目录局部刷新（精确替换前缀防双拼，留痕触发来源与实际映射路径）。"""
    clean_created = [p for p in (paths or ()) if _norm_path(p)]
    clean_deleted = [p for p in (deleted_paths or ()) if _norm_path(p)]
    if not clean_created and not clean_deleted:
        return {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": [], "message": "no_dirty_dirs"}

    summary: dict[str, Any] = {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": []}
    try:
        targets = list(
            db.execute(
                select(ExternalMediaTarget)
                .where(ExternalMediaTarget.enabled.is_(True))
                .order_by(ExternalMediaTarget.id.asc())
            )
            .scalars()
            .all()
        )
    except Exception as exc:
        logger.warning("查询外部媒体库目标失败：%s", exc, exc_info=True)
        return {**summary, "ok": False, "message": str(exc)}

    summary["total"] = len(targets)
    if not targets:
        return {**summary, "ok": True, "message": "no_enabled_target"}

    all_dirs = list(dict.fromkeys(clean_created + clean_deleted))
    for target in targets:
        kind = _text(getattr(target, "kind", "")).lower()
        extra = _parse_extra_config(target)
        strm_map = extra.get("strm_path_map")
        if kind == "emby":
            url = _text(getattr(target, "url", ""))
            token = _text(getattr(target, "token", ""))
            prefix = getattr(target, "path_prefix", None)
            meta_box: dict[str, Any] = {}
            if not url or not token:
                ok_one, mapped, msg_one = False, [], "Emby/Jellyfin 目标缺少 url 或 token"
            else:
                ok_one, mapped = _emby_notify_paths(
                    url,
                    token,
                    clean_created,
                    prefix,
                    deleted_paths=clean_deleted,
                    strm_root_dir=strm_root_dir,
                    strm_path_map=strm_map,
                    meta_out=meta_box,
                )
                status_hint = f" HTTP {meta_box['http_status']}" if meta_box.get("http_status") else ""
                msg_one = (
                    f"STRM 变动目录局部刷新成功（{len(mapped)} 个目录{status_hint}）"
                    if ok_one
                    else f"STRM 变动目录局部刷新失败（{len(mapped)} 个目录{status_hint}）"
                )
            if not ok_one:
                target.last_error = msg_one[:2000]
            write_refresh_log(
                db,
                target,
                trigger=trigger,
                success=ok_one,
                message=msg_one,
                detail={
                    "mode": "strm_dirty_dirs",
                    "source_trigger": source_trigger or trigger,
                    "strm_root_dir": strm_root_dir,
                    "paths": mapped,
                    "created_paths": meta_box.get("created_paths") or [],
                    "deleted_paths": meta_box.get("deleted_paths") or [],
                    "deleted_count": len(clean_deleted),
                    "http_status": meta_box.get("http_status"),
                    "endpoint_used": meta_box.get("endpoint_used"),
                    "error": meta_box.get("error"),
                },
            )
            _log_line(log, f"局部刷新媒体库 {getattr(target, 'name', '')}(emby): {msg_one}")
            res_entry = {"target_id": int(target.id), "name": target.name, "kind": kind, "ok": ok_one, "message": msg_one, "paths": mapped}
        else:
            mapped_for_other = [
                apply_strm_path_mapping(
                    d,
                    strm_root_dir=strm_root_dir,
                    path_prefix=getattr(target, "path_prefix", None),
                    strm_path_map=strm_map,
                )
                for d in all_dirs
            ]
            outcome = refresh_target(db, target, paths=mapped_for_other, trigger=trigger, log=log)
            ok_one = bool(outcome.get("ok"))
            res_entry = {"target_id": int(target.id), "name": target.name, "kind": kind, "ok": ok_one, "message": outcome.get("message")}
        if ok_one:
            summary["success"] += 1
        else:
            summary["failed"] += 1
        summary["targets"].append(res_entry)

    summary["ok"] = summary["failed"] == 0
    return summary


def refresh_all_enabled(
    db: Session,
    *,
    paths: Sequence[str] | None = None,
    trigger: str = _TRIGGER_POST_PROCESS,
    log: list[str] | None = None,
) -> dict[str, Any]:
    """刷新所有 enabled=True 的目标（整理后处理链用）。

    单个目标失败不影响其它目标；返回 `{ok, total, success, failed, targets}`。
    """
    summary: dict[str, Any] = {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": []}
    try:
        targets = list(
            db.execute(
                select(ExternalMediaTarget)
                .where(ExternalMediaTarget.enabled.is_(True))
                .order_by(ExternalMediaTarget.id.asc())
            )
            .scalars()
            .all()
        )
    except Exception as exc:
        logger.warning("查询外部媒体库目标失败：%s", exc, exc_info=True)
        _log_line(log, f"刷新媒体库跳过：查询目标失败 {exc}")
        return {**summary, "ok": False, "message": str(exc)}

    summary["total"] = len(targets)
    if not targets:
        _log_line(log, "刷新媒体库跳过：没有启用的目标")
        summary["ok"] = False
        summary["message"] = "no_enabled_target"
        return summary

    for target in targets:
        try:
            outcome = refresh_target(db, target, paths=paths, trigger=trigger, log=log)
        except Exception as exc:  # 单目标异常隔离
            logger.warning("刷新目标失败 target=%s: %s", getattr(target, "id", None), exc, exc_info=True)
            outcome = {"ok": False, "message": f"异常：{exc}", "detail": {"error": repr(exc)}}
            try:
                target.last_error = _text(outcome["message"])[:2000]
                write_refresh_log(
                    db,
                    target,
                    trigger=trigger,
                    success=False,
                    message=_text(outcome["message"])[:2000] or None,
                    detail=outcome.get("detail"),
                )
            except Exception:  # 连留痕都失败就只能放弃了
                logger.warning("写刷新留痕失败 target=%s", getattr(target, "id", None), exc_info=True)
        summary["targets"].append(
            {
                "id": getattr(target, "id", None),
                "name": getattr(target, "name", None),
                "kind": getattr(target, "kind", None),
                "ok": bool(outcome["ok"]),
                "message": outcome.get("message"),
            }
        )
        if outcome["ok"]:
            summary["success"] += 1
        else:
            summary["failed"] += 1

    db.flush()
    summary["ok"] = summary["success"] > 0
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
