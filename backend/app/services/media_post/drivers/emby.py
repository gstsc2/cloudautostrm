import logging
import re
from app.core.net_safety import scrub_sensitive_text

from app.services.media_post.drivers.safe_http import safe_media_request


logger = logging.getLogger(__name__)


class Emby:

    default_config = {
        "url": "",  # Emby服务器地址
        "token": "",  # Emby服务器token
        "user_id": "",  # 可选：Emby 可见 UserId（GAP-13 优先走 /Users/{uid}/Items）
    }
    default_task_config = {
        "try_match": True,  # 是否尝试匹配
        "media_id": "",  # 媒体ID，当为0时不刷新
    }
    is_active = False

    def __init__(self, **kwargs):
        self.plugin_name = self.__class__.__name__.lower()
        self.url = ""
        self.token = ""
        self.user_id = ""
        self._cached_user_id = ""
        probe = bool(kwargs.pop("probe", True))
        if kwargs:
            for key, _ in self.default_config.items():
                if key in kwargs:
                    setattr(self, key, kwargs[key])
                elif key in ("url", "token"):
                    logger.warning("%s 模块缺少必要参数: %s", self.plugin_name, key)
            if self.url and self.token:
                if not probe:
                    self.is_active = True
                elif self.get_info():
                    self.is_active = True

    def run(self, task, **kwargs):
        task_config = task.get("addition", {}).get(
            self.plugin_name, self.default_task_config
        )
        if media_id := task_config.get("media_id"):
            if media_id != "0":
                self.refresh(media_id)
        elif task_config.get("try_match"):
            if match_media_id := self.search(task["taskname"]):
                self.refresh(match_media_id)
                task_config["media_id"] = match_media_id
                task.setdefault("addition", {})[self.plugin_name] = task_config
                return task

    def _emby_request(self, method: str, sub_path: str, *, timeout: float | tuple[float, float] = (5.0, 30.0), **kwargs):
        """v2.50.0 (M-22): 兼容 Emby（/emby/...）与无前缀 Jellyfin（/...）的 404 自动回退请求（逐跳 SSRF 校验）。"""
        base = str(self.url or "").rstrip("/")
        clean_sub = "/" + str(sub_path or "").lstrip("/")
        resp = safe_media_request(method, f"{base}/emby{clean_sub}", timeout=timeout, **kwargs)
        if resp.status_code == 404 and not (method == "DELETE" and "could not find a part of the path" in resp.text.lower()):
            resp = safe_media_request(method, f"{base}{clean_sub}", timeout=timeout, **kwargs)
        return resp

    def _auth_headers(self) -> dict[str, str]:
        tok = str(getattr(self, "token", "") or "").strip()
        return {
            "X-Emby-Token": tok,
            "Authorization": f'MediaBrowser Token="{tok}"',
        }

    def get_info(self):
        headers = self._auth_headers()
        querystring = {}
        try:
            response = self._emby_request("GET", "/System/Info", headers=headers, params=querystring, timeout=15)
            ctype = str(response.headers.get("Content-Type") or "")
            if response.status_code == 200 and "application/json" in ctype:
                data = response.json()
                logger.info("Emby/Jellyfin媒体库: %s v%s", data.get("ServerName", ""), data.get("Version", ""))
                return True
            logger.warning("Emby/Jellyfin媒体库: 连接失败 HTTP %s %s", response.status_code, response.text[:200])
        except Exception as e:
            logger.exception("获取Emby/Jellyfin媒体库信息出错: %s", e)
        return False

    def refresh(self, emby_id):
        if not emby_id:
            return False
        headers = self._auth_headers()
        querystring = {
            "Recursive": "true",
            "MetadataRefreshMode": "FullRefresh",
            "ImageRefreshMode": "FullRefresh",
            "ReplaceAllMetadata": "false",
            "ReplaceAllImages": "false",
        }
        try:
            response = self._emby_request(
                "POST", f"/Items/{emby_id}/Refresh", headers=headers, params=querystring
            )
            if response.status_code in (200, 204) and response.text == "":
                logger.info("🎞️ 刷新Emby/Jellyfin媒体库：成功")
                return True
            logger.warning("🎞️ 刷新Emby/Jellyfin媒体库：HTTP %s %s", response.status_code, response.text[:200])
        except Exception as e:
            logger.exception("刷新Emby/Jellyfin媒体库出错: %s", e)
        return False

    def scan_library(self, library_id):
        """轻量触发单媒体库新增文件扫描（Default 模式，发现新作品而不重刮存量全部元数据与图片）。"""
        if not library_id:
            return False
        querystring = {
            "Recursive": "true",
            "MetadataRefreshMode": "Default",
            "ImageRefreshMode": "Default",
            "ReplaceAllMetadata": "false",
            "ReplaceAllImages": "false",
        }
        try:
            response = self._emby_request(
                "POST", f"/Items/{library_id}/Refresh", headers=self._auth_headers(), params=querystring
            )
            return response.status_code in (200, 204)
        except Exception as exc:
            logger.warning("Emby scan_library(%s) 异常: %s", library_id, exc)
            return False

    def _resolve_visible_user_id(self) -> str:
        """GAP-13: 优先使用显式配置或自动发现 Emby 可见管理员 UserId，避免全局 /Items 权限域漏命中。"""
        explicit = str(getattr(self, "user_id", "") or "").strip()
        if explicit:
            return explicit
        cached = str(getattr(self, "_cached_user_id", "") or "").strip()
        if cached:
            return cached
        try:
            resp = self._emby_request("GET", "/Users", headers=self._auth_headers(), timeout=10)
            ctype = str(resp.headers.get("Content-Type") or "")
            if resp.status_code == 200 and "application/json" in ctype:
                users = resp.json()
                if isinstance(users, list):
                    # 优先选择未禁用的管理员账号，其次首个未禁用账号
                    enabled_users = [
                        u for u in users
                        if isinstance(u, dict)
                        and str(u.get("Id") or "").strip()
                        and not bool((u.get("Policy") or {}).get("IsDisabled"))
                    ]
                    admin = next(
                        (u for u in enabled_users if bool((u.get("Policy") or {}).get("IsAdministrator"))),
                        None,
                    )
                    picked = admin or (enabled_users[0] if enabled_users else None)
                    if picked is not None:
                        uid = str(picked["Id"]).strip()
                        self._cached_user_id = uid
                        return uid
        except Exception as exc:
            logger.debug("Emby _resolve_visible_user_id fallback to /Items: %s", exc)
        return ""

    def search(self, media_name):
        if not media_name:
            return ""
        headers = self._auth_headers()
        querystring = {
            "IncludeItemTypes": "Series",
            "StartIndex": 0,
            "SortBy": "SortName",
            "SortOrder": "Ascending",
            "ImageTypeLimit": 0,
            "Recursive": "true",
            "SearchTerm": media_name,
            "Limit": 10,
            "IncludeSearchTypes": "false",
        }
        uid = self._resolve_visible_user_id()
        endpoints = [f"/Users/{uid}/Items", "/Items"] if uid else ["/Items"]
        for endpoint in endpoints:
            try:
                response = self._emby_request("GET", endpoint, headers=headers, params=querystring)
                ctype = str(response.headers.get("Content-Type") or "")
                if response.status_code == 200 and "application/json" in ctype:
                    data = response.json()
                    items = data.get("Items") if isinstance(data, dict) else None
                    if items:
                        for item in items:
                            if isinstance(item, dict) and item.get("IsFolder"):
                                logger.info("🎞️ 《%s》匹配到Emby/Jellyfin媒体库ID：%s (endpoint=%s)", item.get("Name"), item.get("Id"), endpoint)
                                return item["Id"]
                else:
                    logger.warning("🎞️ 搜索Emby/Jellyfin媒体库(%s)：HTTP %s %s", endpoint, response.status_code, response.text[:200])
            except Exception as e:
                logger.exception("搜索Emby/Jellyfin媒体库(%s)出错: %s", endpoint, e)
        return ""

    @staticmethod
    def _norm_emby_path(raw: str) -> str:
        return str(raw or "").strip().replace("\\", "/").rstrip("/")

    def list_virtual_folders(self) -> list[dict[str, object]]:
        """拉取 Emby/Jellyfin VirtualFolders（含 ItemId 与 Locations），供路径校验与定向库刷新复用。"""
        if not self.url or not self.token:
            return []
        try:
            resp = self._emby_request("GET", "/Library/VirtualFolders", headers=self._auth_headers())
            if resp.status_code != 200:
                return []
            raw = resp.json()
            rows = raw if isinstance(raw, list) else (raw.get("Items") if isinstance(raw, dict) else [])
            out: list[dict[str, object]] = []
            for item in rows or []:
                if not isinstance(item, dict):
                    continue
                lid = str(item.get("ItemId") or item.get("Id") or "").strip()
                if not lid:
                    continue
                out.append(
                    {
                        "id": lid,
                        "name": str(item.get("Name") or "").strip(),
                        "type": str(item.get("CollectionType") or "").strip(),
                        "paths": [self._norm_emby_path(p) for p in (item.get("Locations") or []) if str(p or "").strip()],
                    }
                )
            return out
        except Exception as exc:
            logger.debug("Emby list_virtual_folders skipped: %s", exc)
            return []

    def refresh_library_root(self) -> bool:
        """触发 Emby/Jellyfin 全库增量扫描（POST /Library/Refresh）。"""
        if not self.url or not self.token:
            return False
        try:
            resp = self._emby_request("POST", "/Library/Refresh", headers=self._auth_headers())
            return resp.status_code in (200, 204)
        except Exception as exc:
            logger.warning("Emby refresh_library_root 异常: %s", exc)
            return False

    def has_media_at_path(self, mapped_dir_path: str) -> bool | None:
        """检查 Emby/Jellyfin 中是否已存在对应目录的 Series/Movie（True=已存在，False=全新作品未入库，None=查询失败）。"""
        import re as _re

        norm_dir = self._norm_emby_path(mapped_dir_path)
        if not norm_dir or not self.url or not self.token:
            return None
        parts = [p for p in norm_dir.split("/") if p]
        if not parts:
            return None
        work_leaf = parts[-1]
        if len(parts) >= 2 and _re.fullmatch(r"(?i)(?:season\s*\d+|s\d{1,2}|specials|第\s*\d+\s*季)", work_leaf):
            work_leaf = parts[-2]
        search_term = _re.sub(r"\s*(?:\(\d{4}\)|\[[^\]]+\])\s*", " ", work_leaf).strip() or work_leaf
        uid = self._resolve_visible_user_id()
        endpoints = [f"/Users/{uid}/Items", "/Items"] if uid else ["/Items"]
        params = {
            "IncludeItemTypes": "Series,Movie",
            "Recursive": "true",
            "Fields": "Path",
            "SearchTerm": search_term,
            "Limit": 25,
        }
        norm_dir_low = norm_dir.casefold()
        got_ok_response = False
        for endpoint in endpoints:
            try:
                resp = self._emby_request("GET", endpoint, headers=self._auth_headers(), params=params)
                ctype = str(resp.headers.get("Content-Type") or "")
                if resp.status_code != 200 or "application/json" not in ctype:
                    continue
                got_ok_response = True
                data = resp.json()
                items = data.get("Items") if isinstance(data, dict) else None
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    item_path = self._norm_emby_path(str(item.get("Path") or "")).casefold()
                    if not item_path:
                        continue
                    if item_path == norm_dir_low or norm_dir_low.startswith(item_path + "/"):
                        return True
                    # Movies expose a file path. A child Series folder does not prove its parent is indexed.
                    if item_path.startswith(norm_dir_low + "/"):
                        rel = item_path[len(norm_dir_low) + 1:]
                        if "/" not in rel and rel.endswith(".strm"):
                            return True
                break
            except Exception as exc:
                logger.debug("Emby has_media_at_path(%s) failed: %s", endpoint, exc)
        return False if got_ok_response else None

    def _series_empty(self, item, item_id):
        count = item.get("ChildCount")
        if count is not None:
            return type(count) is int and count == 0
        resp = self._emby_request("GET", "/Items", headers=self._auth_headers(),
                                  params={"ParentId": item_id, "Recursive": "true", "Limit": 1})
        data = resp.json() if resp.status_code == 200 else None
        return isinstance(data, dict) and data.get("Items") == [] and data.get("TotalRecordCount", 0) == 0

    def _query_item_ids_for_strm_path(self, mapped_strm_path: str, *, directory=False) -> list[str]:
        """精确按映射后的 .strm 完整路径反查 Emby ItemId（严格比对 item.Path，绝不误删异路径条目）。"""
        import posixpath

        norm_target = self._norm_emby_path(mapped_strm_path)
        if not norm_target or (not directory and not norm_target.lower().endswith(".strm")):
            return []
        stem = posixpath.splitext(posixpath.basename(norm_target))[0].strip()
        uid = self._resolve_visible_user_id()
        endpoints = [f"/Users/{uid}/Items", "/Items"] if uid else ["/Items"]

        query_variants: list[dict[str, object]] = [
            {
                "Recursive": "true",
                "Fields": "Path",
                "IncludeItemTypes": "Series,Movie" if directory else "Episode,Movie,Video",
                "Path": norm_target,
                "Limit": 20,
            }
        ]
        if stem:
            query_variants.append(
                {
                    "Recursive": "true",
                    "Fields": "Path",
                    "IncludeItemTypes": "Series,Movie" if directory else "Episode,Movie,Video",
                    "SearchTerm": stem,
                    "Limit": 30,
                }
            )

        matched_ids: list[str] = []
        for params in query_variants:
            for endpoint in endpoints:
                try:
                    resp = self._emby_request("GET", endpoint, headers=self._auth_headers(), params=params)
                    ctype = str(resp.headers.get("Content-Type") or "")
                    if resp.status_code != 200 or "application/json" not in ctype:
                        continue
                    data = resp.json()
                    items = data.get("Items") if isinstance(data, dict) else None
                    for item in items or []:
                        if not isinstance(item, dict):
                            continue
                        item_id = str(item.get("Id") or "").strip()
                        item_path = self._norm_emby_path(str(item.get("Path") or ""))
                        if directory and item.get("Type") not in {"Series", "Movie"}:
                            continue
                        if re.fullmatch(r"[a-zA-Z0-9_-]+", item_id) and item_path == norm_target and item_id not in matched_ids:
                            if directory and item.get("Type") == "Series" and not self._series_empty(item, item_id):
                                continue
                            matched_ids.append(item_id)
                    break
                except Exception as exc:
                    logger.debug("Emby _query_item_ids_for_strm_path(%s) failed: %s", endpoint, exc)
            if matched_ids:
                break
        return matched_ids

    def delete_items_by_paths(self, mapped_strm_paths: list[str] | tuple[str, ...], *, directory=False,
                              still_missing=None, retry=None) -> dict[str, object]:
        """三端删除联动：对精确命中已删 .strm 路径的 Emby 条目调用 DELETE /emby/Items/{id}。"""
        deleted_ids: list[str] = []
        matched_paths: list[str] = []
        errors: list[str] = []
        permission_denied = False
        if not self.url or not self.token:
            return {"deleted_ids": [], "deleted_count": 0, "matched_paths": [], "permission_denied": False, "errors": []}

        clean_paths: list[str] = []
        seen: set[str] = set()
        for raw_p in mapped_strm_paths or ():
            np = self._norm_emby_path(str(raw_p or ""))
            if np and (directory or np.lower().endswith(".strm")) and np not in seen:
                seen.add(np)
                clean_paths.append(np)

        for mp in clean_paths[:100]:
            if permission_denied:
                break
            item_ids = (self._query_item_ids_for_strm_path(mp, directory=True) if directory
                        else self._query_item_ids_for_strm_path(mp))
            if directory and len(item_ids) != 1:
                continue
            for item_id in item_ids:
                try:
                    if still_missing and not still_missing(mp):
                        continue

                    def send(key=item_id):
                        return self._emby_request("DELETE", f"/Items/{key}", headers=self._auth_headers(), timeout=15)

                    resp = send()
                    if retry and resp.status_code == 404 and "could not find a part of the path" in resp.text.lower():
                        repeated = retry(mp, send)
                        if repeated is not None:
                            resp = repeated
                        if resp.status_code == 404:
                            errors.append(f"DELETE /Items/{item_id} missing parent")
                            continue
                    if resp.status_code in (200, 204):
                        deleted_ids.append(item_id)
                        if mp not in matched_paths:
                            matched_paths.append(mp)
                    elif resp.status_code == 404:
                        continue
                    elif resp.status_code in (401, 403):
                        permission_denied = True
                        errors.append(f"Emby API 密钥缺少删除媒体权限（HTTP {resp.status_code}），已降级为局部目录刷新")
                        break
                    else:
                        errors.append(f"DELETE /Items/{item_id} HTTP {resp.status_code}")
                except Exception as exc:
                    errors.append(f"DELETE /Items/{item_id}: {scrub_sensitive_text(str(exc))}")
        return {
            "deleted_ids": deleted_ids,
            "deleted_count": len(deleted_ids),
            "matched_paths": matched_paths,
            "permission_denied": permission_denied,
            "errors": errors[:10],
        }
