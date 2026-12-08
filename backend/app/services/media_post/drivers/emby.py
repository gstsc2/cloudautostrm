import logging
import requests


logger = logging.getLogger(__name__)


class Emby:

    default_config = {
        "url": "",  # Emby服务器地址
        "token": "",  # Emby服务器token
    }
    default_task_config = {
        "try_match": True,  # 是否尝试匹配
        "media_id": "",  # 媒体ID，当为0时不刷新
    }
    is_active = False

    def __init__(self, **kwargs):
        self.plugin_name = self.__class__.__name__.lower()
        if kwargs:
            for key, _ in self.default_config.items():
                if key in kwargs:
                    setattr(self, key, kwargs[key])
                else:
                    logger.warning("%s 模块缺少必要参数: %s", self.plugin_name, key)
            if self.url and self.token:
                if self.get_info():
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

    def _emby_request(self, method: str, sub_path: str, *, timeout: float | tuple[float, float] = 15, **kwargs):
        """v2.50.0 (M-22): 兼容 Emby（/emby/...）与无前缀 Jellyfin（/...）的 404 自动回退请求。"""
        base = str(self.url or "").rstrip("/")
        clean_sub = "/" + str(sub_path or "").lstrip("/")
        resp = requests.request(method, f"{base}/emby{clean_sub}", timeout=timeout, **kwargs)
        if resp.status_code == 404:
            resp = requests.request(method, f"{base}{clean_sub}", timeout=timeout, **kwargs)
        return resp

    def get_info(self):
        headers = {"X-Emby-Token": self.token}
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
        headers = {"X-Emby-Token": self.token}
        querystring = {
            "Recursive": "true",
            "MetadataRefreshMode": "FullRefresh",
            "ImageRefreshMode": "FullRefresh",
            "ReplaceAllMetadata": "false",
            "ReplaceAllImages": "false",
        }
        try:
            response = self._emby_request(
                "POST", f"/Items/{emby_id}/Refresh", headers=headers, params=querystring, timeout=15
            )
            if response.status_code in (200, 204) and response.text == "":
                logger.info("🎞️ 刷新Emby/Jellyfin媒体库：成功")
                return True
            logger.warning("🎞️ 刷新Emby/Jellyfin媒体库：HTTP %s %s", response.status_code, response.text[:200])
        except Exception as e:
            logger.exception("刷新Emby/Jellyfin媒体库出错: %s", e)
        return False

    def search(self, media_name):
        if not media_name:
            return ""
        headers = {"X-Emby-Token": self.token}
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
        try:
            response = self._emby_request("GET", "/Items", headers=headers, params=querystring, timeout=15)
            ctype = str(response.headers.get("Content-Type") or "")
            if response.status_code == 200 and "application/json" in ctype:
                data = response.json()
                if data.get("Items"):
                    for item in data["Items"]:
                        if item.get("IsFolder"):
                            logger.info("🎞️ 《%s》匹配到Emby/Jellyfin媒体库ID：%s", item.get("Name"), item.get("Id"))
                            return item["Id"]
            else:
                logger.warning("🎞️ 搜索Emby/Jellyfin媒体库：HTTP %s %s", response.status_code, response.text[:200])
        except Exception as e:
            logger.exception("搜索Emby/Jellyfin媒体库出错: %s", e)
        return ""
